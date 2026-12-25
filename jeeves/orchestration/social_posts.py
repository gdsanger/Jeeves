"""Social posts from the person's own website, published through Buffer (ADR 0142).

Every few days Jeeves suggests one post about one article, for each network the person picked
(LinkedIn, Facebook, Instagram). Nothing is posted without the person's approval of exactly that.

- **Which article** is decided by code: the person enters the address of a page that lists the
  articles as Markdown links (``llms.txt``). Links to the same host, outside the start page and
  legal pages, count. One of those not used yet is drawn at random; used are those suggested
  before and those the person marked as posted by hand. When all are used nothing is suggested
  and the page says so; the list is read again every day, so a new article ends that. The page
  and the article are read through the ``web`` connection. The person may instead pick any
  article of that list, also a used one, and add a hint on what the text is for; nothing else
  about the post changes.
- **When**: a random number of days (``JEEVES_SOCIAL_DAYS_MIN`` to ``_MAX``) after the person
  decided on the last post, so suggestions never pile up. One open post at a time (database
  constraint). While Jeeves is paused nothing is suggested. A run that failed is tried again
  the next day.
- **What**: the skill ``social-post`` writes one text per network and hashtags and has no
  actions. Code removes any address the model wrote, adds the article's link (marked with
  network and article as ``utm_*`` parameters for the website's statistics) and builds one
  proposal with one action per network, Buffer's ``create_post`` (classified *write*). Channel,
  link and image come from the settings and the picked article, never from the model.
- **Images** are the article page's own ``og:image`` entries (same host, JPEG or PNG). LinkedIn
  and Facebook show the first one as link preview; Instagram gets the one closest to 4:5. A page
  without a usable image gets no Instagram post.
- **Category C, fixed**: a public post cannot be taken back unseen, no rule lowers it. The
  person edits the texts and leaves networks out on the proposal page and approves what is left
  there, or hands it to Buffer as drafts only (``saveToDraft``), which publishes nothing.

The networks are independent: if Buffer refuses one post, the others still go out; the refused
one is never retried. Buffer publishes asynchronously: an executed proposal means that Buffer
took the posts.

**When a post appears is Buffer's decision**: every post goes into the channel's queue
(``addToQueue``) and takes the next free slot of the schedule the person keeps in Buffer.
"""

from __future__ import annotations

import json
import logging
import random
import re
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.connections.web import Refused, host_of, normalize
from jeeves.skills.models import SkillRun

from . import service
from .models import SocialPost, SocialSettings, Task

logger = logging.getLogger(__name__)

FETCH_TOOL = "fetch_page"
POST_TOOL = "create_post"
ACCOUNT_TOOL = "get_account"
CHANNELS_TOOL = "list_channels"
CATEGORY = "C"
CONTEXTS = ["privat"]
JSON_START_RE = re.compile(r"[\[{]")
SHAPE_DEPTH = 4
SHAPE_MAX = 900
HINT_MAX = 500
QUEUE_MODE = "addToQueue"  # Buffer picks the slot, nothing is posted at once
HASHTAGS_MAX = 5  # Instagram takes no more, as Buffer documents it
FIRST_HOUR = 8  # no suggestion in the middle of the night
SKIPPED_PAGES = ("impressum", "datenschutz")
LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)([^\n]*)")
DATE_RE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
URL_RE = re.compile(r"(?:👉\s*)?(?:https?://\S+|www\.\S+|\[LINK\])")


IMAGE_TYPES = (".jpg", ".jpeg", ".png")
IMAGE_RATIO = 4 / 5  # what fills most of an Instagram feed
IMAGE_RATIOS = (0.75, 1.91)  # what Instagram accepts (width / height)


@dataclass(frozen=True)
class Network:
    label: str
    text_max: int  # as Buffer documents it


#: In the order the posts go out. The keys are Buffer's ``service`` names and the fields of the
#: skill's result.
NETWORKS = {
    "linkedin": Network("LinkedIn", 3000),
    "facebook": Network("Facebook", 5000),
    "instagram": Network("Instagram", 2200),
}


class SocialError(Exception):
    def __init__(self, message: str, *, reason: str, detail: str = ""):
        super().__init__(message)
        self.reason = reason
        self.detail = detail  # shown to the person, never logged


@dataclass(frozen=True)
class Article:
    url: str
    title: str
    day: str = ""


# Settings -------------------------------------------------------------------------------


def settings_of(user) -> SocialSettings:
    row, _ = SocialSettings.objects.get_or_create(user=user)
    return row


def configure(user, *, enabled: bool, index_url: str, channels: dict, by_user) -> SocialSettings:
    """The person sets source, channels (``{network: {"id", "name"}}``) and the switch.
    Switching on makes the first post due."""
    index_url = (index_url or "").strip()
    if index_url:
        try:
            index_url = normalize(index_url)
        except Refused as exc:
            raise SocialError("Not a public https address.", reason="index_url") from exc
    chosen = {}
    for network in NETWORKS:
        channel = channels.get(network) or {}
        channel_id = str(channel.get("id") or "").strip()
        if not channel_id:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", channel_id):
            raise SocialError("Not a channel id.", reason="channel")
        name = " ".join(str(channel.get("name") or "").split())[:200]
        chosen[network] = {"id": channel_id, "name": name}
    if enabled and not (index_url and chosen):
        raise SocialError("Source and channel are needed.", reason="incomplete")
    settings_of(user)
    with transaction.atomic():
        row = SocialSettings.objects.select_for_update().get(user=user)
        if enabled and not row.enabled:
            row.next_on = timezone.localdate()
        row.enabled, row.index_url, row.channels = enabled, index_url, chosen
        row.save()
        audit.record(
            action="orchestration.social_configured",
            on_behalf_of=user,
            actor_user=by_user,
            details={"enabled": enabled, "networks": list(chosen)},
        )
    return row


def _tool(slug: str, name: str, classification: str, **extra) -> Connection:
    connection = Connection.objects.filter(slug=slug, enabled=True, **extra).first()
    if connection is None:
        raise SocialError(f"Connection {slug} is not active.", reason="no_connection")
    tool = Tool.objects.filter(connection=connection, name=name).first()
    if tool is None or not tool.is_callable or tool.classification != classification:
        raise SocialError(f"Tool {slug}/{name} is not classified.", reason="tool_not_classified")
    return connection


def _call(connection: Connection, name: str, arguments: dict, *, user) -> ToolResult:
    try:
        result = call_tool(connection, name, arguments, on_behalf_of=user)
    except (McpError, ToolRefused) as exc:
        logger.warning("%s failed: %s", name, type(exc).__name__)
        raise SocialError(f"{name} failed.", reason="call_failed") from None
    if result.is_error:
        raise SocialError(f"{name} reported an error.", reason="call_failed")
    return result


def _json_in(text: str) -> list:
    """Every JSON object or list inside a text. Buffer may put other words around it, such as
    the remaining quota."""
    decoder, found, position = json.JSONDecoder(), [], 0
    while match := JSON_START_RE.search(text, position):
        try:
            value, position = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            position = match.start() + 1
        else:
            if value:
                found.append(value)
    return found


def _dicts(value):
    """Every object inside a tool answer, also inside a string that holds JSON: Buffer does not
    document how it nests them."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _dicts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _dicts(item)
    elif isinstance(value, str):
        for item in _json_in(value):
            yield from _dicts(item)


def _answer(result: ToolResult) -> list:
    """The structured part and the texts: either may carry the data, or only the quota."""
    return [result.structured, *result.texts]


def _organization_ids(value) -> list[str]:
    """The ids of the topmost objects below ``organizations``, not of what they contain."""
    if isinstance(value, dict):
        found = value.get("id") or value.get("organizationId")
        if isinstance(found, str) and found:
            return [found]
        value = list(value.values())
    if isinstance(value, list):
        return [found for item in value for found in _organization_ids(item)]
    return []


def _shape(value, depth: int = 0) -> str:
    """What an answer looks like, for the person to pass on: names of fields and kinds of
    values, never a value."""
    if isinstance(value, dict):
        if depth >= SHAPE_DEPTH:
            return "{…}"
        fields = [f"{str(k)[:40]}: {_shape(v, depth + 1)}" for k, v in list(value.items())[:20]]
        return "{" + ", ".join(fields) + "}"
    if isinstance(value, list):
        return f"[{len(value)} × {_shape(value[0], depth + 1)}]" if value else "[]"
    if isinstance(value, str):
        inside = _json_in(value)
        if inside:
            return "Text mit " + " und ".join(_shape(v, depth) for v in inside[:3])
        return f"Text ({len(value)} Zeichen)"
    return "leer" if value is None else type(value).__name__


def _unreadable(tool: str, result: ToolResult) -> SocialError:
    parts = [f"Struktur {_shape(result.structured)}"] if result.structured is not None else []
    parts += [_shape(text) for text in result.texts[:3]]
    detail = f"{tool}: " + ("; ".join(parts) or "keine Inhalte")
    return SocialError(f"{tool} not understood.", reason="unreadable", detail=detail[:SHAPE_MAX])


def channels(user) -> list[dict]:
    """The channels of the Buffer account Jeeves can post to, read on the person's click. An
    answer code cannot read is reported with its shape, never taken for "no channels"."""
    slug = settings.JEEVES_SOCIAL_CONNECTION
    read = Tool.Classification.READ
    connection = _tool(slug, ACCOUNT_TOOL, read)
    _tool(slug, CHANNELS_TOOL, read)
    account = _call(connection, ACCOUNT_TOOL, {}, user=user)
    organizations = []
    for item in _dicts(_answer(account)):
        for key in ("organizations", "organization", "currentOrganization"):
            organizations += _organization_ids(item.get(key))
    if not organizations:
        raise _unreadable(ACCOUNT_TOOL, account)
    found: dict[str, dict] = {}
    unread = None
    for organization in dict.fromkeys(organizations):
        listed = _call(connection, CHANNELS_TOOL, {"organizationId": organization}, user=user)
        known = False
        for item in _dicts(_answer(listed)):
            known = known or bool(item.get("service")) or item.get("channels") == []
            network = str(item.get("service") or "").lower()
            channel_id = item.get("id") or item.get("channelId")
            if network in NETWORKS and channel_id:
                found[str(channel_id)] = {
                    "network": network,
                    "id": str(channel_id),
                    "name": str(item.get("displayName") or item.get("name") or channel_id)[:200],
                    "disconnected": item.get("isDisconnected") is True,
                }
        if not known:
            unread = unread or _unreadable(CHANNELS_TOOL, listed)
    if not found and unread is not None:
        raise unread
    return list(found.values())


# Picking the article --------------------------------------------------------------------


def parse_index(text: str, index_url: str) -> list[Article]:
    """The articles a Markdown list names: same host as the list, no start or legal page."""
    host, found = host_of(index_url), {}
    for title, raw, rest in LINK_RE.findall(text):
        try:
            url = normalize(raw)
        except Refused:
            continue
        path = urlsplit(url).path
        name = path.rsplit("/", 1)[-1].split(".")[0].lower()
        if host_of(url) != host or path == "/" or url == index_url or name in SKIPPED_PAGES:
            continue
        # A description may mention another date: only the one right behind the link counts.
        day = DATE_RE.search(rest.split(":", 1)[0])
        found.setdefault(
            url, Article(url[:500], " ".join(title.split())[:300], day.group(1) if day else "")
        )
    return list(found.values())


def _used(user) -> set[str]:
    """Articles suggested before, whatever became of it, or posted by hand."""
    posts = SocialPost.objects.filter(on_behalf_of=user)
    return set(
        posts.filter(Q(proposal__isnull=False) | Q(by_hand=True)).values_list(
            "article_url", flat=True
        )
    )


def pick(user, articles: list[Article]) -> Article | None:
    """One at random that was not used yet, ``None`` if there is none: never a repetition."""
    used = _used(user)
    fresh = [a for a in articles if a.url not in used]
    return random.choice(fresh) if fresh else None


def _listed(articles: list[Article], url: str) -> Article:
    article = next((a for a in articles if a.url == url), None)
    if article is None:
        raise SocialError("Not in the list of articles.", reason="not_listed")
    return article


def choices(user) -> list[dict]:
    """The articles the person can pick from, read on their click, in the order of the list."""
    row = settings_of(user)
    if not row.index_url:
        raise SocialError("Source and channel are needed.", reason="incomplete")
    used = _used(user)
    return [
        {"url": a.url, "title": a.title, "day": a.day, "used": a.url in used}
        for a in _articles(row)
    ]


def mark_posted(user, article_url: str) -> SocialPost:
    """The person posted about this article by hand: it is not drawn any more."""
    article = _listed(_articles(settings_of(user)), article_url)
    post, _ = SocialPost.objects.get_or_create(
        on_behalf_of=user,
        article_url=article.url,
        by_hand=True,
        defaults={"article_title": article.title, "settled": True},
    )
    return post


def unmark_posted(user, pk: int) -> None:
    """Take the mark back. Only a mark is ever removed, never a suggested post."""
    if SocialPost.objects.filter(on_behalf_of=user, by_hand=True, pk=pk).delete()[0]:
        SocialSettings.objects.filter(user=user).update(exhausted=False)


def _page(url: str, *, user) -> dict:
    connection = _tool(
        settings.JEEVES_WEB_CONNECTION,
        FETCH_TOOL,
        Tool.Classification.READ,
        kind=Connection.Kind.WEB,
    )
    return _call(connection, FETCH_TOOL, {"url": url}, user=user).structured or {}


def _articles(row: SocialSettings) -> list[Article]:
    page = _page(row.index_url, user=row.user)
    articles = parse_index(str(page.get("text") or ""), row.index_url)
    if not articles:
        raise SocialError("The list names no article.", reason="no_articles")
    return articles


def usable_images(images, article_url: str) -> list[dict]:
    """The page's own images Buffer can fetch: same host as the article, JPEG or PNG."""
    found = []
    for image in images if isinstance(images, list) else []:
        url = str(image.get("url") or "") if isinstance(image, dict) else ""
        path = urlsplit(url).path.lower()
        if host_of(url) == host_of(article_url) and path.endswith(IMAGE_TYPES) and len(url) <= 500:
            found.append({k: image[k] for k in ("url", "width", "height", "alt") if image.get(k)})
    return found


def feed_image(images: list[dict]) -> dict | None:
    """The image for Instagram: the one closest to 4:5 within what Instagram accepts. An image
    whose page does not name its size only counts if there is no better one."""
    fitting, unknown = [], []
    for image in images:
        if not (image.get("width") and image.get("height")):
            unknown.append(image)
            continue
        ratio = image["width"] / image["height"]
        if IMAGE_RATIOS[0] <= ratio <= IMAGE_RATIOS[1]:
            fitting.append((abs(ratio - IMAGE_RATIO), image))
    if fitting:
        return min(fitting, key=lambda pair: pair[0])[1]
    return unknown[0] if unknown else None


# Suggesting -----------------------------------------------------------------------------


def suggest(
    user, *, article_url: str = "", hint: str = "", by_schedule: bool = False
) -> SocialPost:
    """Pick an article and queue the skill. One open post per person. ``article_url``: the
    person's own pick, which must stand in their list; ``hint``: what the text is for."""
    row = settings_of(user)
    if not (row.index_url and row.channels):
        raise SocialError("Source and channel are needed.", reason="incomplete")
    if not settings.JEEVES_SOCIAL_SKILL:
        raise SocialError("No skill configured.", reason="no_skill")
    settle(user)
    if SocialPost.objects.filter(on_behalf_of=user, settled=False).exists():
        raise SocialError("A post is already open.", reason="open")
    _tool(settings.JEEVES_SOCIAL_CONNECTION, POST_TOOL, Tool.Classification.WRITE)
    articles = _articles(row)
    article = _listed(articles, article_url) if article_url else pick(user, articles)
    if article is None:
        SocialSettings.objects.filter(pk=row.pk).update(exhausted=True)
        raise SocialError("Every article was used.", reason="all_used")
    images = usable_images(_page(article.url, user=user).get("images"), article.url)
    if set(row.channels) == {"instagram"} and feed_image(images) is None:
        raise SocialError("The article has no image for Instagram.", reason="no_image")
    earlier = SocialPost.objects.filter(
        on_behalf_of=user, article_url=article.url, proposal__status=Proposal.Status.EXECUTED
    ).count()
    inputs = {
        "article_url": article.url,
        "article_title": article.title,
        "earlier_posts": earlier,
    }
    if hint := hint.strip()[:HINT_MAX]:
        inputs["hint"] = hint
    try:
        with transaction.atomic():
            post = SocialPost.objects.create(
                on_behalf_of=user,
                article_url=article.url,
                article_title=article.title,
                images=images,
            )
            post.task = service.submit(
                Task.Kind.SKILL,
                settings.JEEVES_SOCIAL_SKILL,
                inputs,
                on_behalf_of=user,
                origin=Task.Origin.SCHEDULE if by_schedule else Task.Origin.USER,
                origin_urn=str(post.urn),
                contexts=CONTEXTS,
                followup=Task.Followup.SOCIAL_POST,
            )
            post.save(update_fields=["task"])
            SocialSettings.objects.filter(pk=row.pk).update(exhausted=False)
    except IntegrityError as exc:
        raise SocialError("A post is already open.", reason="open") from exc
    return post


def tracked(url: str, network: str) -> str:
    """The article's address with the usual ``utm_*`` parameters, so the website's own statistics
    can tell which network and which article's post a visitor came from. Nothing about a person."""
    parts = urlsplit(url)
    page = re.sub(r"[^a-z0-9]+", "-", parts.path.rsplit(".", 1)[0].lower()).strip("-")
    query = [(k, v) for k, v in parse_qsl(parts.query) if not k.startswith("utm_")]
    query += [("utm_source", network), ("utm_medium", "social"), ("utm_campaign", page[:100])]
    return urlunsplit(parts._replace(query=urlencode(query)))


def compose(network: str, text: str, hashtags, url: str) -> str:
    """The post as it goes out: the model's text without any address, the article's link, tags.
    Links in an Instagram caption cannot be clicked, so it only names the website."""
    body = re.sub(r"\n{3,}", "\n\n", URL_RE.sub("", text)).strip()
    tags = []
    for tag in hashtags if isinstance(hashtags, list) else []:
        tag = re.sub(r"[^\w]", "", str(tag))
        if tag and f"#{tag}" not in tags:
            tags.append(f"#{tag}")
    if network == "instagram":
        tail = f"\n\nDer ganze Artikel steht auf {host_of(url)}."
    else:
        tail = f"\n👉 {tracked(url, network)}"
    tail += f"\n\n{' '.join(tags[:HASHTAGS_MAX])}" if tags else ""
    return body[: NETWORKS[network].text_max - len(tail)].rstrip() + tail


def _actions(post: SocialPost, channels: dict, result: dict) -> list[dict]:
    """One ``create_post`` per picked network. Buffer takes either a link or an image."""
    actions = []
    for network in NETWORKS:
        channel = channels.get(network)
        image = feed_image(post.images) if network == "instagram" else None
        if not channel or (network == "instagram" and image is None):
            continue
        arguments = {
            "channelId": channel["id"],
            "schedulingType": "automatic",
            "mode": QUEUE_MODE,
            "text": compose(
                network, str(result.get(network) or ""), result.get("hashtags"), post.article_url
            ),
        }
        targets = ["channelId", "metadata"]
        link = {"linkAttachment": {"url": tracked(post.article_url, network)}}
        if network == "linkedin":
            arguments["metadata"] = {"linkedin": link}
        elif network == "facebook":
            arguments["metadata"] = {"facebook": {"type": "post", **link}}
        else:
            arguments["metadata"] = {"instagram": {"type": "post", "shouldShareToFeed": True}}
            asset = {"url": image["url"]}
            if image.get("alt"):
                asset["metadata"] = {"altText": image["alt"]}
            arguments["assets"] = [{"image": asset}]
            targets.append("assets")
        preview = image or (post.images[0] if post.images else {})
        actions.append(
            {
                "name": f"post_{network}",
                "connection": settings.JEEVES_SOCIAL_CONNECTION,
                "tool": POST_TOOL,
                "arguments": arguments,
                "target_args": targets,
                "independent": True,  # one network refusing its post does not stop the others
                "shown": {
                    "network": network,
                    "channel": channel["name"] or channel["id"],
                    "url": post.article_url,
                    "image": preview.get("url", ""),
                },
            }
        )
    return actions


def apply_post(task: Task, run: SkillRun | None) -> str:
    """Code turns the written text into the proposal. Returns its URN, "" if there is none."""
    post = SocialPost.objects.filter(task=task).first()
    if post is None or post.proposal_id or run is None:
        return ""
    if run.status != SkillRun.Status.OK or not isinstance(run.result, dict):
        # An unclear run made its own proposal; the person's click on it settles the post.
        pk = str(run.proposal_urn or "").rsplit(":", 1)[-1]
        if pk.isdigit():
            SocialPost.objects.filter(pk=post.pk).update(proposal_id=int(pk))
        return ""
    channels = settings_of(post.on_behalf_of).channels
    actions = _actions(post, channels, run.result)
    if not actions:
        return ""  # the person removed the channels meanwhile
    names = ", ".join(NETWORKS[a["shown"]["network"]].label for a in actions)
    summary = f"Vorschlag für {names} zum Artikel „{post.article_title}“."
    if "instagram" in channels and feed_image(post.images) is None:
        summary += " Ohne Instagram: Die Artikelseite nennt kein passendes Bild."
    with transaction.atomic():
        proposal = approvals.create(
            skill=run.skill,
            run_urn=str(run.urn),
            category=CATEGORY,  # never lowered by a rule: it is public
            title=f"Social-Post: {post.article_title}",
            actions=actions,
            on_behalf_of=post.on_behalf_of,
            summary=summary,
            contexts=run.contexts or CONTEXTS,
        )
        SocialPost.objects.filter(pk=post.pk).update(proposal=proposal)
        SkillRun.objects.filter(pk=run.pk).update(proposal_urn=str(proposal.urn))
    return str(proposal.urn)


# The schedule ---------------------------------------------------------------------------


def _gap() -> int:
    low = max(1, settings.JEEVES_SOCIAL_DAYS_MIN)
    return random.randint(low, max(low, settings.JEEVES_SOCIAL_DAYS_MAX))


def settle(user) -> None:
    """Close the open post once it is decided and schedule the next one from that day. A run
    that ended without a proposal is tried again the next day."""
    with transaction.atomic():
        row = SocialSettings.objects.select_for_update().filter(user=user).first()
        post = (
            SocialPost.objects.select_for_update(of=("self",))
            .select_related("proposal", "task")
            .filter(on_behalf_of=user, settled=False)
            .first()
        )
        if row is None or post is None:
            return
        if post.proposal is not None:
            if post.proposal.status in (*Proposal.OPEN, Proposal.Status.APPROVED):
                return
            decided = timezone.localdate(post.proposal.decided_at or timezone.now())
            row.next_on = decided + timedelta(days=_gap())
        elif post.task is not None and post.task.status in Task.OPEN:
            return
        else:
            row.next_on = timezone.localdate() + timedelta(days=1)
        row.save(update_fields=["next_on", "updated_at"])
        post.settled = True
        post.save(update_fields=["settled"])


def run_scheduled(*, today: date | None = None) -> int:
    """Schedule ``jeeves:social``: settle decided posts, suggest one where it is due."""
    today = today or timezone.localdate()
    suggested = 0
    for row in SocialSettings.objects.select_related("user"):
        settle(row.user)
        row.refresh_from_db()
        if (
            not row.enabled
            or service.is_paused()
            or timezone.localtime().hour < FIRST_HOUR
            or (row.next_on and row.next_on > today)
            or SocialPost.objects.filter(on_behalf_of=row.user, settled=False).exists()
        ):
            continue
        try:
            suggest(row.user, by_schedule=True)
        except SocialError as exc:
            logger.warning("Social post suggestion skipped: %s", exc.reason)
            SocialSettings.objects.filter(pk=row.pk).update(next_on=today + timedelta(days=1))
        else:
            suggested += 1
    return suggested


# The proposal page ----------------------------------------------------------------------


def _network(action: dict) -> str:
    network = (action.get("shown") or {}).get("network")
    return network if network in NETWORKS else ""


def post_view(proposal: Proposal) -> dict | None:
    """What the proposal page shows: the article and, per network, channel, text and image."""
    if proposal.skill != settings.JEEVES_SOCIAL_SKILL or not proposal.actions:
        return None
    if not all(_network(a) for a in proposal.actions):
        return None
    executions = {e.index: e for e in proposal.executions.all()}
    posts = []
    for index, action in enumerate(proposal.actions):
        network, arguments = _network(action), action["arguments"]
        posts.append(
            {
                "network": network,
                "label": NETWORKS[network].label,
                "channel": action["shown"].get("channel", ""),
                "image": action["shown"].get("image", ""),
                "text": arguments.get("text", ""),
                "max": NETWORKS[network].text_max,
                "execution": executions.get(index),
            }
        )
    return {
        "url": proposal.actions[0]["shown"].get("url", ""),
        "draft": proposal.actions[0]["arguments"].get("saveToDraft") is True,
        "posts": posts,
    }


def _checked(network: str, text: str) -> str:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        raise SocialError("Empty text.", reason="empty")
    if len(text) > NETWORKS[network].text_max:
        raise SocialError("Text too long.", reason="too_long")
    if network == "instagram" and len(re.findall(r"#\w", text)) > HASHTAGS_MAX:
        raise SocialError("Too many hashtags.", reason="hashtags")
    return text


def _change(
    proposal: Proposal, *, by_user, texts: dict, expected_fingerprint: str, extra: dict
) -> Proposal:
    """Write the texts of the page into the proposal, all or none. ``texts``: ``{network: text}``;
    a network that is not in it keeps its text."""
    if post_view(proposal) is None:
        raise SocialError("Not a social post.", reason="not_post")
    changes = {}
    for index, action in enumerate(proposal.actions):
        network = _network(action)
        arguments = {k: v for k, v in extra.items() if action["arguments"].get(k) != v}
        if network in texts:
            text = _checked(network, texts[network])
            if text != action["arguments"].get("text"):
                arguments["text"] = text
        if arguments:
            changes[index] = arguments
    with transaction.atomic():
        for index, arguments in changes.items():
            proposal = approvals.correct(
                proposal,
                by_user=by_user,
                action_index=index,
                arguments=arguments,
                expected_fingerprint=expected_fingerprint,
            )
            expected_fingerprint = proposal.fingerprint
    return proposal


def edit(proposal: Proposal, *, by_user, texts: dict, expected_fingerprint: str) -> Proposal:
    return _change(
        proposal,
        by_user=by_user,
        texts=texts,
        expected_fingerprint=expected_fingerprint,
        extra={},
    )


def approve(
    proposal: Proposal,
    *,
    by_user,
    texts: dict,
    expected_fingerprint: str,
    networks=None,
    draft_only: bool = False,
    note: str = "",
) -> Proposal:
    """Approve the posts as the person left them on the page, only for ``networks`` (default:
    all). ``draft_only`` leaves them in Buffer as drafts: nothing is published."""
    if post_view(proposal) is None:
        raise SocialError("Not a social post.", reason="not_post")
    offered = [_network(a) for a in proposal.actions]
    keep = [i for i, n in enumerate(offered) if networks is None or n in networks]
    if not keep:
        raise SocialError("No network left.", reason="no_network")
    with transaction.atomic():
        if len(keep) < len(offered):
            proposal = approvals.keep_actions(
                proposal, by_user=by_user, keep=keep, expected_fingerprint=expected_fingerprint
            )
            expected_fingerprint = proposal.fingerprint
        changed = _change(
            proposal,
            by_user=by_user,
            texts=texts,
            expected_fingerprint=expected_fingerprint,
            # The mode is set again: a proposal from before the queue still says "shareNow".
            extra={"mode": QUEUE_MODE} | ({"saveToDraft": True} if draft_only else {}),
        )
        if changed.fingerprint != proposal.fingerprint:
            expected_fingerprint = changed.fingerprint
    proposal = approvals.approve(
        changed, by_user=by_user, expected_fingerprint=expected_fingerprint, note=note
    )
    settle(proposal.on_behalf_of)
    return proposal


def history(user, limit: int = 20):
    return SocialPost.objects.filter(on_behalf_of=user).select_related("proposal", "task")[:limit]


def counts(user) -> dict:
    return SocialPost.objects.filter(
        on_behalf_of=user, proposal__status=Proposal.Status.EXECUTED
    ).aggregate(posts=Count("pk"), articles=Count("article_url", distinct=True))
