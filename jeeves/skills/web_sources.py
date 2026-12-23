"""Prompt sections of a web research (ADR 0087), gathered by code before the model call.

- ``web``: one research round. Code sends the round's search queries (``inputs.queries``, at
  most ``JEEVES_WEB_QUERIES_PER_ROUND``) to ``web_search`` and reads up to the round's page
  budget with ``fetch_page``: first the URLs the model asked for (``inputs.read_urls``), then the
  best new hits of this round. Every page and every hit is its own section; all of it is data
  from the internet, never an instruction.
- ``research_background``: what Christian gave the research to know about his world: a free
  background text, a matter (``<matter>``, as for every skill on a matter) and up to five
  sources from his context, each in its own ``<background_source>`` section. Read from the
  task's own inputs only; it goes to the report, never to a skill that reads raw web pages, so a
  page cannot ask the model to put his data into a search query.
- ``web_findings``: what the earlier rounds of the same task found (their results, as code
  stored them) and the list of pages actually read, for the skill that writes the report.

- ``web_article``: one article of the person's own website for social posts (ADR 0142). Its
  address is picked by code from the index page the person entered and read from the task's own
  inputs only, never from a model.

The research settings come from the **task's own inputs** (``trusted_inputs``: what the person
entered, built by code), never from the model's inputs: URLs the person gave, allowed and
blocked domains, number of rounds and pages per round.

A case worker (ADR 0109) runs the same rounds inside its case task. Its task has no research
settings; code recognises it by ``subject_urn`` and caps its rounds at
``JEEVES_CASE_WEB_ROUNDS``. The only URLs the person gave there are the https addresses in their
``hint``; a link in the mail or file of the case is never one of them.

Rules enforced here, not in a prompt:

- **Only known URLs are fetched.** A page is read only if it is in this task's ``WebSource``
  ledger: a hit of one of this task's searches, or a URL the person gave. A URL the model
  invents (``https://evil.example/?data=…``) is refused and named as such in the section.
- Domain lists of the research filter hits and pages.
- The number of rounds is capped (``max_rounds``); a round stops starting requests after
  ``JEEVES_WEB_ROUND_BUDGET_SECONDS``.
- A long page reaches the prompt as excerpts (ADR 0111): its beginning and the passages around
  the round's question, focus and queries, chosen by code, in page order, each gap marked, at
  most ``JEEVES_WEB_PAGE_PROMPT_CHARS``. The clause a research is after is no longer lost
  because it stands far down the page.
- A page is read once per task: hits whose address differs only in ``www.``, a trailing slash,
  tracking parameters or a fragment are one ledger entry, and a fetched page that ends at the
  address of a page already read (redirect) is noted as a duplicate instead of a second section.
- Every search is priced and checked against the monthly budget (``gateway.begin_service_call``)
  and booked on the skill run, so the agent's cost limit sees it.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import parse_qsl, urlsplit

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from jeeves.ai import gateway
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.connections.web import Refused, domain_matches, host_of, normalize
from jeeves.context import matters
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN

from .models import SkillRun, WebQuery, WebSource

logger = logging.getLogger(__name__)

SEARCH_TOOL = "web_search"
FETCH_TOOL = "fetch_page"
HITS_PER_QUERY = 8
DOMAINS_MAX = 20
URLS_MAX = 10
FINDINGS_MAX_CHARS = 40_000
REFUSALS = {
    "robots": "robots.txt verbietet das Lesen",
    "blocked_address": "Adresse im eigenen Netz, gesperrt",
    "not_https": "nur https",
    "credentials": "Adresse mit Zugangsdaten",
    "port": "ungewöhnlicher Port",
    "bad_url": "keine gültige Adresse",
    "dns": "Name nicht auflösbar",
    "timeout": "Zeitüberschreitung",
    "network": "Netzwerkfehler",
    "too_large": "zu groß",
    "content_type": "Dateityp nicht lesbar (kein Text, HTML oder PDF)",
    "no_text": "kein lesbarer Text",
    "unreadable": "nicht lesbar",
    "redirects": "zu viele Weiterleitungen",
    "unknown_url": "nicht aus einer Suche dieser Recherche und nicht von Christian",
    "domain": "Domain durch die Recherche ausgeschlossen",
    "tool": "Werkzeug fehlt oder ist nicht als lesend eingestuft",
    "duplicate": "dieselbe Seite wurde schon gelesen",
}


def _escape(text: str) -> str:
    """Page text cannot close or open one of our sections."""
    return text.replace("</web", "<\\/web").replace("<web", "<\\web")


def _attr(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)[1:-1]


def _strings(value, *, limit: int, length: int) -> list[str]:
    if not isinstance(value, list):
        return []
    seen, items = set(), []
    for item in value:
        if isinstance(item, str) and item.strip():
            text = " ".join(item.split())[:length]
            if text.lower() not in seen:
                seen.add(text.lower())
                items.append(text)
    return items[:limit]


def _domains(value) -> list[str]:
    domains = []
    for item in _strings(value, limit=DOMAINS_MAX, length=253):
        domain = item.lower().strip().strip(".")
        if domain.startswith(("http://", "https://")):
            domain = host_of(domain)
        if domain.startswith("www."):
            domain = domain[4:]
        if domain and "." in domain and "/" not in domain:
            domains.append(domain)
    return domains


URL_IN_TEXT = re.compile(r"https://[^\s<>\"'()\[\]{}]+")


def _hint_urls(trusted: dict) -> list[str]:
    """https addresses the person typed: into a case's hint (ADR 0109) or, for a case they
    started themselves, into its instruction (``text`` of a ``jeeves:case``, ADR 0110)."""
    texts = [trusted.get("hint")]
    if str(trusted.get("subject_urn") or "").startswith("jeeves:case:"):
        texts.append(trusted.get("text"))
    return [
        m.group(0).rstrip(".,;:!?")
        for text in texts
        if isinstance(text, str)
        for m in URL_IN_TEXT.finditer(text)
    ]


def is_case(trusted: dict) -> bool:
    """A case worker's task (ADR 0101) rather than a web research of its own."""
    return isinstance(trusted, dict) and bool(trusted.get("subject_urn"))


def research_settings(trusted: dict) -> dict:
    """The person's settings of a research, from the task's own inputs."""
    trusted = trusted if isinstance(trusted, dict) else {}
    case = is_case(trusted)

    def number(key, default, ceiling):
        value = trusted.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
            return min(value, ceiling)
        return default

    given = _hint_urls(trusted) if case else trusted.get("urls")
    urls = []
    for url in _strings(given, limit=URLS_MAX, length=2000):
        try:
            urls.append(normalize(url))
        except Refused:
            continue
    return {
        "urls": urls,
        "allowed": _domains(trusted.get("allowed_domains")),
        "blocked": _domains(trusted.get("blocked_domains")),
        "max_rounds": (
            max(0, min(int(settings.JEEVES_CASE_WEB_ROUNDS), settings.JEEVES_WEB_ROUNDS_MAX))
            if case
            else number("max_rounds", 4, settings.JEEVES_WEB_ROUNDS_MAX)
        ),
        "pages": number(
            "pages_per_round",
            settings.JEEVES_WEB_PAGES_PER_ROUND,
            settings.JEEVES_WEB_PAGES_PER_ROUND_MAX,
        ),
    }


def domain_ok(url: str, conf: dict) -> bool:
    host = host_of(url)
    if conf["blocked"] and domain_matches(host, conf["blocked"]):
        return False
    return not conf["allowed"] or domain_matches(host, conf["allowed"])


def _connection(tool_name: str) -> Connection | None:
    connection = Connection.objects.filter(
        slug=settings.JEEVES_WEB_CONNECTION, kind=Connection.Kind.WEB, enabled=True
    ).first()
    if connection is None:
        return None
    tool = Tool.objects.filter(connection=connection, name=tool_name).first()
    if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
        return None
    return connection


TRACKING = re.compile(r"^(utm_[a-z]+|gclid|fbclid|mc_[a-z]+|ref|ref_src)$", re.IGNORECASE)


def url_key(url: str) -> str:
    """What makes two addresses the same page for the ledger: host without ``www.``, path
    without trailing slash, query without tracking parameters, no fragment."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return str(url or "")
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    query = "&".join(
        sorted(
            f"{k}={v}"
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not TRACKING.match(k)
        )
    )
    return f"{host}{path}" + (f"?{query}" if query else "")


def _known_by_key(task_urn: str) -> dict:
    return {url_key(s.url): s for s in WebSource.objects.filter(task_urn=task_urn).order_by("pk")}


WORD = re.compile(r"[\wÄÖÜäöüß]{4,}", re.UNICODE)
HEAD_CHARS = 1500
BLOCK_CHARS = 1200
GAP = "\n[…]\n"


STEM = 6


def _stem(word: str) -> str:
    """A crude stem (the first letters), so "refund" finds "refunds" and "cancel" finds
    "cancellations"."""
    return word.casefold()[:STEM]


def search_terms(*texts) -> set[str]:
    """Stems of the words of at least four letters from the round's question, focus and
    queries."""
    terms = set()
    for text in texts:
        if isinstance(text, str):
            terms.update(_stem(w) for w in WORD.findall(text))
        elif isinstance(text, list):
            terms |= search_terms(*text)
    return terms


def _blocks(text: str) -> list[str]:
    """The page in blocks: paragraphs, long ones split at line ends or every ``BLOCK_CHARS``."""
    blocks = []
    for paragraph in re.split(r"\n\s*\n", text):
        while len(paragraph) > BLOCK_CHARS:
            cut = paragraph.rfind("\n", 0, BLOCK_CHARS)
            cut = cut if cut > BLOCK_CHARS // 3 else BLOCK_CHARS
            blocks.append(paragraph[:cut])
            paragraph = paragraph[cut:]
        if paragraph.strip():
            blocks.append(paragraph)
    return blocks


def excerpt(text: str, terms: set[str], limit: int) -> tuple[str, bool]:
    """The page as it goes into a prompt: whole if it fits, else its beginning and the blocks
    with the most search terms (with the block before each, often its heading), in page order
    with gaps marked. Returns ``(text, shortened)``. Code only, no model."""
    if len(text) <= limit:
        return text, False
    blocks = _blocks(text)
    chosen, size = set(), 0
    head = min(HEAD_CHARS, limit // 4)
    for index, block in enumerate(blocks):
        if size + len(block) > head:
            break
        chosen.add(index)
        size += len(block) + 2

    def score(index: int) -> int:
        words = [_stem(w) for w in WORD.findall(blocks[index])]
        return sum(1 for w in words if w in terms) + 3 * len(terms & set(words))

    ranked = sorted(
        (i for i in range(len(blocks)) if i not in chosen),
        key=lambda i: (-score(i), i),
    )
    for index in ranked:
        if not terms or score(index) == 0:
            break
        for candidate in (index - 1, index):
            if candidate < 0 or candidate in chosen:
                continue
            cost = len(blocks[candidate]) + len(GAP)
            if size + cost > limit:
                continue
            chosen.add(candidate)
            size += cost
        if size >= limit:
            break
    if size < limit:
        # Room left (few matches): continue the beginning in page order.
        for index in range(len(blocks)):
            if index in chosen:
                continue
            cost = len(blocks[index]) + len(GAP)
            if size + cost > limit:
                break
            chosen.add(index)
            size += cost
    parts, previous = [], -1
    for index in sorted(chosen):
        if previous >= 0 and index != previous + 1:
            parts.append(GAP.strip())
        parts.append(blocks[index])
        previous = index
    if previous != len(blocks) - 1:
        parts.append(GAP.strip())
    return "\n\n".join(parts)[: limit + 200], True


def _register_person_urls(task_urn: str, conf: dict) -> None:
    for position, url in enumerate(conf["urls"]):
        WebSource.objects.get_or_create(
            task_urn=task_urn,
            url=url,
            defaults={"origin": WebSource.Origin.PERSON, "round": 0, "rank": position},
        )


def _search(connection, query: str, conf: dict, *, task_urn, round_no, on_behalf_of, run_urn):
    """One search, priced and booked; the hits go into the ledger. Returns ``(hits, problem)``."""
    choice = gateway.ModelChoice(
        settings.JEEVES_WEB_SEARCH_PROVIDER, settings.JEEVES_WEB_SEARCH_MODEL
    )
    sent = query
    if len(conf["allowed"]) == 1:
        sent = f"{query} site:{conf['allowed'][0]}"
    try:
        price = gateway.begin_service_call(choice, skill="web_search", run_urn=run_urn)
    except gateway.GatewayError as exc:
        WebQuery.objects.create(
            task_urn=task_urn, round=round_no, query=sent[:400], error_type=exc.error_type[:50]
        )
        return [], {"no_price": "kein Preis für die Websuche", "budget_exceeded": "Budget"}.get(
            exc.error_type, exc.error_type
        )
    started = time.monotonic()
    try:
        result = call_tool(
            connection,
            SEARCH_TOOL,
            {"query": sent, "count": HITS_PER_QUERY},
            on_behalf_of=on_behalf_of,
        )
        problem = (result.structured or {}).get("error", "tool_error") if result.is_error else ""
    except (McpError, ToolRefused) as exc:
        result, problem = None, getattr(exc, "reason", "") or getattr(exc, "error_type", "error")
    gateway.settle_service_call(
        choice,
        price,
        ok=not problem,
        error_type=str(problem),
        skill="web_search",
        run_urn=run_urn,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    hits = [] if problem else (result.structured or {}).get("results") or []
    kept, known = [], _known_by_key(task_urn)
    for rank, hit in enumerate(hits):
        url = hit.get("url") if isinstance(hit, dict) else None
        if not isinstance(url, str) or not domain_ok(url, conf):
            continue
        same = known.get(url_key(url))
        if same is not None:
            kept.append((same, False, hit))
            continue
        source, created = WebSource.objects.get_or_create(
            task_urn=task_urn,
            url=url[:2000],
            defaults={
                "origin": WebSource.Origin.SEARCH,
                "title": str(hit.get("title") or "")[:300],
                "snippet": str(hit.get("snippet") or "")[:600],
                "query": query[:400],
                "round": round_no,
                "rank": rank,
            },
        )
        known[url_key(source.url)] = source
        kept.append((source, created, hit))
    WebQuery.objects.create(
        task_urn=task_urn,
        round=round_no,
        query=sent[:400],
        hits=len(kept),
        error_type=str(problem)[:50],
    )
    return kept, str(problem)


def _read(connection, source: WebSource, *, round_no, on_behalf_of) -> tuple[dict | None, str]:
    """Fetch one ledger page. Returns ``(page, problem)``."""
    try:
        result = call_tool(connection, FETCH_TOOL, {"url": source.url}, on_behalf_of=on_behalf_of)
        problem = (result.structured or {}).get("error", "tool_error") if result.is_error else ""
    except (McpError, ToolRefused) as exc:
        result, problem = None, "tool"
        logger.warning("fetch_page failed: %s", type(exc).__name__)
    source.read_round = round_no
    source.read_at = timezone.now()
    if problem:
        source.status, source.error_type = WebSource.Status.REFUSED, str(problem)[:50]
        source.save(update_fields=["status", "error_type", "read_round", "read_at"])
        return None, str(problem)
    page = result.structured or {}
    source.final_url = str(page.get("final_url") or source.url)[:2000]
    if not source.title and page.get("title"):
        source.title = str(page["title"])[:300]
    landed = url_key(source.final_url)
    twin = (
        WebSource.objects.filter(task_urn=source.task_urn, status=WebSource.Status.READ)
        .exclude(pk=source.pk)
        .only("url", "final_url")
    )
    if any(landed in (url_key(t.url), url_key(t.final_url or t.url)) for t in twin):
        source.status, source.error_type = WebSource.Status.REFUSED, "duplicate"
    else:
        source.status, source.error_type = WebSource.Status.READ, ""
    source.save(
        update_fields=["status", "error_type", "read_round", "read_at", "title", "final_url"]
    )
    if source.status != WebSource.Status.READ:
        return None, "duplicate"
    return page, ""


def _page_section(source: WebSource, page: dict, terms: set[str] | None = None) -> str:
    title = page.get("title") or source.title
    text, shortened = excerpt(
        str(page.get("text") or ""), terms or set(), settings.JEEVES_WEB_PAGE_PROMPT_CHARS
    )
    note = ""
    if shortened:
        note = "\n[Seite lang: Anfang und Abschnitte zu den Suchbegriffen; Lücken mit […] markiert]"
    elif page.get("truncated"):
        note = "\n[… gekürzt]"
    page = {**page, "text": text}
    return (
        f'<web_page url="{_attr(source.url)}" title="{_attr(title)}">\n'
        f"{_escape(str(page.get('text') or ''))}{note}\n</web_page>"
    )


def _hits_section(query: str, kept: list, problem: str) -> str:
    head = f'<web_search query="{_attr(query)}">'
    if problem:
        return f"{head}\n(Suche fehlgeschlagen: {problem}.)\n</web_search>"
    if not kept:
        return f"{head}\n(Keine Treffer.)\n</web_search>"
    lines = []
    for position, (source, _created, hit) in enumerate(kept, start=1):
        line = f"{position}. {_escape(source.title or source.url)} — {source.url}"
        snippet = str(hit.get("snippet") or "")
        if snippet:
            line += f"\n   {_escape(snippet)}"
        if hit.get("age"):
            line += f" ({_escape(str(hit['age']))})"
        lines.append(line)
    return f'<web_search query="{_attr(query)}">\n' + "\n".join(lines) + "\n</web_search>"


def web(
    inputs: dict,
    *,
    on_behalf_of,
    task_urn: str = "",
    trusted_inputs: dict | None = None,
    run_urn=None,
    **_,
) -> str:
    if not task_urn:
        return "<web>\n(Keine Recherche zu diesem Lauf.)\n</web>"
    conf = research_settings(trusted_inputs if trusted_inputs is not None else inputs)
    searcher, reader = _connection(SEARCH_TOOL), _connection(FETCH_TOOL)
    if searcher is None and reader is None:
        return (
            "<web>\n(Websuche nicht verfügbar: Verbindung „web“ fehlt oder ihre Werkzeuge sind "
            "nicht als lesend eingestuft.)\n</web>"
        )
    done = WebSource.objects.filter(task_urn=task_urn).aggregate(r=Max("round"))["r"] or 0
    done = max(done, WebQuery.objects.filter(task_urn=task_urn).aggregate(r=Max("round"))["r"] or 0)
    round_no = done + 1
    if round_no > conf["max_rounds"]:
        return (
            f"<web>\n(Rundenlimit erreicht: {conf['max_rounds']} Runden. Keine weitere Suche; "
            "schreibe mit dem Bisherigen weiter.)\n</web>"
        )
    _register_person_urls(task_urn, conf)
    started = time.monotonic()

    def time_left() -> bool:
        return time.monotonic() - started < settings.JEEVES_WEB_ROUND_BUDGET_SECONDS

    parts = [f'<web round="{round_no}" max_rounds="{conf["max_rounds"]}">']
    fresh: list[WebSource] = []
    queries = _strings(
        inputs.get("queries"), limit=settings.JEEVES_WEB_QUERIES_PER_ROUND, length=400
    )
    terms = search_terms(inputs.get("question"), inputs.get("focus"), queries)
    for query in queries:
        if searcher is None:
            parts.append(_hits_section(query, [], REFUSALS["tool"]))
            continue
        if not time_left():
            parts.append(_hits_section(query, [], "Zeitbudget der Runde aufgebraucht"))
            continue
        kept, problem = _search(
            searcher,
            query,
            conf,
            task_urn=task_urn,
            round_no=round_no,
            on_behalf_of=on_behalf_of,
            run_urn=run_urn,
        )
        parts.append(_hits_section(query, kept, problem))
        fresh += [s for s, _c, _h in kept if s.status == WebSource.Status.FOUND]
    if not queries:
        # Keep the round counted even without a search (a round that only reads pages).
        WebQuery.objects.create(task_urn=task_urn, round=round_no, query="", hits=0)

    wanted: list[WebSource] = []
    refused: list[tuple[str, str]] = []
    known = _known_by_key(task_urn)
    for raw in _strings(inputs.get("read_urls"), limit=URLS_MAX, length=2000):
        try:
            url = normalize(raw)
        except Refused as exc:
            refused.append((raw, exc.reason))
            continue
        source = known.get(url_key(url))
        if source is None:
            refused.append((url, "unknown_url"))
        elif not domain_ok(url, conf):
            refused.append((url, "domain"))
        elif source.status == WebSource.Status.FOUND and source not in wanted:
            wanted.append(source)
    if round_no == 1:
        wanted = [
            s
            for s in known.values()
            if s.origin == WebSource.Origin.PERSON and domain_ok(s.url, conf)
        ] + wanted
    seen_ids = {s.pk for s in wanted}
    for source in fresh:
        if source.pk not in seen_ids:
            wanted.append(source)
            seen_ids.add(source.pk)

    read = 0
    for source in wanted:
        if read >= conf["pages"]:
            break
        if source.status != WebSource.Status.FOUND:
            continue
        if reader is None:
            refused.append((source.url, "tool"))
            continue
        if not time_left():
            refused.append((source.url, "timeout"))
            break
        page, problem = _read(reader, source, round_no=round_no, on_behalf_of=on_behalf_of)
        if problem:
            refused.append((source.url, problem))
            continue
        read += 1
        parts.append(_page_section(source, page, terms))

    if refused:
        lines = [f"- {url}: {REFUSALS.get(code, code)}" for url, code in refused]
        parts.append("<web_not_read>\n" + "\n".join(lines) + "\n</web_not_read>")
    earlier = WebSource.objects.filter(
        task_urn=task_urn, status=WebSource.Status.READ, read_round__lt=round_no
    ).count()
    unread = WebSource.objects.filter(task_urn=task_urn, status=WebSource.Status.FOUND).count()
    parts.append(
        f"(Runde {round_no} von höchstens {conf['max_rounds']}: {read} Seiten neu gelesen, "
        f"{earlier} in früheren Runden, {unread} gefundene Seiten noch ungelesen.)"
    )
    parts.append("</web>")
    return "\n".join(parts)


def read_pages(task_urn: str) -> list[WebSource]:
    return list(
        WebSource.objects.filter(task_urn=task_urn, status=WebSource.Status.READ).order_by(
            "read_round", "round", "rank", "pk"
        )
    )


def web_findings(inputs: dict, *, task_urn: str = "", **_) -> str:
    if not task_urn:
        return "<web_findings>\n(Keine Recherche zu diesem Lauf.)\n</web_findings>"
    runs = SkillRun.objects.filter(
        task_urn=task_urn,
        skill=settings.JEEVES_WEB_RESEARCH_ROUND_SKILL,
        status=SkillRun.Status.OK,
    ).order_by("started_at")
    blocks, size = [], 0
    for position, run in enumerate(runs, start=1):
        text = json.dumps(run.result, ensure_ascii=False, indent=1, default=str)
        size += len(text)
        if size > FINDINGS_MAX_CHARS:
            blocks.append("(Weitere Runden gekürzt.)")
            break
        blocks.append(f'<round n="{position}">\n{_escape(text)}\n</round>')
    pages = read_pages(task_urn)
    lines = [f"- {_escape(p.title or p.url)} — {p.url}" for p in pages]
    queries = [q.query for q in WebQuery.objects.filter(task_urn=task_urn) if q.query]
    return (
        "<web_findings>\n"
        + ("\n".join(blocks) or "(Keine Runde mit Ergebnis.)")
        + "\n<pages_read>\n"
        + ("\n".join(lines) or "(Keine Seite gelesen.)")
        + "\n</pages_read>\n<queries>\n"
        + ("\n".join(f"- {_escape(q)}" for q in queries) or "(Keine.)")
        + "\n</queries>\n</web_findings>"
    )


BACKGROUND_MAX = 4000
BACKGROUND_SOURCES_MAX = 5
BACKGROUND_SOURCE_CHARS = 8000


def background_urns(trusted: dict) -> tuple[str, list[str]]:
    """The matter URN and source URNs the person gave, checked as URNs."""
    trusted = trusted if isinstance(trusted, dict) else {}
    matter = trusted.get("matter_urn")
    matter = matter if isinstance(matter, str) and matter.startswith("jeeves:matter:") else ""
    urns = []
    for value in trusted.get("source_urns") or []:
        try:
            urns.append(str(URN.parse(value)))
        except (InvalidURN, TypeError, ValueError):
            continue
    return matter, list(dict.fromkeys(urns))[:BACKGROUND_SOURCES_MAX]


def research_background(inputs: dict, *, trusted_inputs: dict | None = None, **_) -> str:
    trusted = trusted_inputs if isinstance(trusted_inputs, dict) else {}
    parts = []
    text = trusted.get("background")
    if isinstance(text, str) and text.strip():
        parts.append(f"<background>\n{_escape(text.strip()[:BACKGROUND_MAX])}\n</background>")
    matter, urns = background_urns(trusted)
    if matter:
        parts.append(matters.prompt_section(matter))
    for urn in urns:
        body = context.text_for(urn, max_chars=BACKGROUND_SOURCE_CHARS)
        title = context.title_for(urn)
        parts.append(
            f'<background_source urn="{_attr(urn)}" title="{_attr(title)}">\n'
            f"{_escape(body) if body else '(Kein Text gefunden.)'}\n</background_source>"
        )
    if not parts:
        return ""
    return "\n\n".join(parts)


def web_article(inputs: dict, *, on_behalf_of, trusted_inputs: dict | None = None, **_) -> str:
    """The article ``article_url`` of the task's own inputs, as one ``<web_page>`` section."""
    url = str((inputs if trusted_inputs is None else trusted_inputs).get("article_url") or "")
    connection = _connection(FETCH_TOOL)
    problem, page = "", {}
    if not url or connection is None:
        problem = "no_url" if not url else "no_connection"
    else:
        try:
            result = call_tool(connection, FETCH_TOOL, {"url": url}, on_behalf_of=on_behalf_of)
        except (McpError, ToolRefused) as exc:
            logger.warning("fetch_page failed: %s", type(exc).__name__)
            problem = "tool"
        else:
            page = result.structured or {}
            problem = str(page.get("error") or "tool_error") if result.is_error else ""
            if not problem and host_of(str(page.get("final_url") or url)) != host_of(url):
                problem = "other_host"  # a redirect must not swap the article for another site
    if problem:
        return f"<web_page>(Der Artikel konnte nicht gelesen werden: {problem}.)</web_page>"
    return _page_section(WebSource(url=url), page)
