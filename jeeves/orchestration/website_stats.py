"""Visits of the person's own website for the weekly review (ADR 0143).

``ensure`` reads one finished reporting week from Umami (connection of kind ``umami``) and keeps
its totals as one ``WebsiteWeek``. A week read completely is never read again, so the same report
gives the same figures even after Umami deletes old data. A failed read keeps a short code and is
tried again the next time a report is generated. Reading happens only when a report is generated
(a click or the schedule), never on a page view.

- Visitors, visits and page views; the most read pages without the start page; the websites
  visitors came from; and visitors per social post, by the ``utm_*`` parameters the post's link
  carries (``social_posts.tracked``). Instagram posts have no link and are not counted.
- If Umami started counting within the week, the week is marked partial: its figures are shown
  with the start date, but not compared. A week before the first visit is unavailable, not zero.

Code only, no model. Totals only: nothing about a single visitor is asked for or stored.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

from django.utils import timezone

from jeeves.connections.models import Connection
from jeeves.connections.umami import UmamiClient, UmamiError

from . import social_posts
from .models import SocialPost, WebsiteWeek

PAGES = 5
REFERRERS = 6
CAMPAIGNS = 100
START_PAGES = {"/", "/index.html"}
NOT_COUNTING = "not_counting"
REASONS = {
    "": "noch nie gelesen",
    NOT_COUNTING: "Umami zählte in dieser Woche noch nicht",
    "unreachable": "Umami ist nicht erreichbar",
    "forbidden": "Umami lehnt den API-Schlüssel ab",
    "not_found": "Umami kennt die Adresse oder die Website-ID nicht",
    "config_invalid": "Verbindung unvollständig: Adresse, Website-ID oder API-Schlüssel",
}


def connection() -> Connection | None:
    """The first enabled Umami connection. One website is enough for one person."""
    return (
        Connection.objects.filter(kind=Connection.Kind.UMAMI, enabled=True).order_by("pk").first()
    )


def _website_id(source: Connection) -> str:
    return str((source.config or {}).get("website_id") or "").strip().lower()[:36]


def _posts(client: UmamiClient, week) -> list[dict]:
    rows = []
    for network, info in social_posts.NETWORKS.items():
        for campaign, visitors in client.metrics(
            "utmCampaign",
            week.start_at,
            week.end_at,
            limit=CAMPAIGNS,
            utmSource=network,
            utmMedium="social",
        ):
            rows.append({"network": info.label, "campaign": campaign, "visitors": visitors})
    return sorted(rows, key=lambda r: (-r["visitors"], r["campaign"], r["network"]))


def _read(client: UmamiClient, week) -> dict:
    since = client.counting_since()
    if since is None or since >= week.end_at:
        raise UmamiError("Umami did not count yet.", reason=NOT_COUNTING)
    domain = client.domain()
    pages = client.metrics("path", week.start_at, week.end_at, limit=PAGES + len(START_PAGES))
    referrers = client.metrics("referrer", week.start_at, week.end_at, limit=REFERRERS)
    return {
        **client.stats(week.start_at, week.end_at),
        "domain": domain,
        "counted_from": (timezone.localdate(since).isoformat() if since > week.start_at else None),
        "pages": [
            # Anyone can send Umami a path: only a real one may become a link on the page.
            {"path": path, "visitors": count}
            for path, count in pages
            if path.startswith("/") and path not in START_PAGES
        ][:PAGES],
        "referrers": [{"domain": name, "visitors": count} for name, count in referrers],
        "posts": _posts(client, week),
    }


def ensure(week, *, http=None) -> WebsiteWeek | None:
    """Read a finished week once. ``None`` without a connection; a failure never raises, so a
    report is generated without these figures."""
    source = connection()
    if source is None or week.end_at > timezone.now():
        return None
    row, _created = WebsiteWeek.objects.get_or_create(
        website_id=_website_id(source), week_start=week.start
    )
    if row.read_at is not None:
        return row
    try:
        row.figures = _read(UmamiClient(source, http), week)
    except UmamiError as exc:
        row.error_code = exc.reason
    else:
        row.read_at, row.error_code = timezone.now(), ""
    row.save()
    return row


def _titles(user) -> dict[str, str]:
    """Campaign of a post's link to the title of its article."""
    titles: dict[str, str] = {}
    for url, title in SocialPost.objects.filter(on_behalf_of=user).values_list(
        "article_url", "article_title"
    ):
        query = parse_qs(urlsplit(social_posts.tracked(url, "linkedin")).query)
        titles.setdefault(query.get("utm_campaign", [""])[0], title)
    return titles


def figures(user, week) -> tuple[dict, dict] | None:
    """The stored figures of a week and the state of the source, or ``None`` if no website is
    connected. Reads only what ``ensure`` stored."""
    source = connection()
    if source is None:
        return None
    row = WebsiteWeek.objects.filter(website_id=_website_id(source), week_start=week.start).first()
    available = bool(row and row.read_at)
    state = {
        "key": "umami",
        "label": "Umami (Homepage)",
        "available": available,
        "read_at": row.read_at.isoformat() if available else None,
        "read_at_text": (f"{timezone.localtime(row.read_at):%d.%m.%Y %H:%M}" if available else ""),
        "reason": ""
        if available
        else REASONS.get(row.error_code if row else "", "Umami hat unerwartet geantwortet"),
    }
    if not available:
        return {"available": False, "reason": state["reason"]}, state
    titles = _titles(user)
    data = row.figures
    return {
        "available": True,
        **data,
        "posts": [{**p, "title": titles.get(p["campaign"], p["campaign"])} for p in data["posts"]],
    }, state
