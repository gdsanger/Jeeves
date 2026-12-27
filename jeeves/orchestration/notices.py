"""Notices: things in business applications that wait for the person (ADR 0036).

``poll_notices`` (schedule ``jeeves:notices``) calls one *read* tool per watch through the tool
gate, turns each entry into a ``Notice`` with a pure parser and resolves notices the source no
longer lists. No model call, no write tool, no task: a notice only points to the place where the
person acts (Agira, GitHub). Confirming or merging is never done by Jeeves.

The ``kigis-invoices`` and ``kigis-tasks`` watches (ADR 0046) read KiGis' open outgoing invoices
and the person's open KiGis tasks. They are *board* watches (``needs_you=False``): their notices
feed the KiGis tile on the dashboard and never count towards "Braucht dich".

The ``agira-items``, ``agira-closed`` and ``agira-jobs`` watches (ADR 0053) read Agira's open
issues, the issues closed in the last days and the Agent Queue jobs that are queued or running.
They are board watches too and feed the Agira tile; only ``agira-queue`` (jobs waiting for a
human) counts towards "Braucht dich".

The ``kigis-drafts`` watch (ADR 0054) reads KiGis' outgoing invoices still in draft, e.g. those
a contract run created. Unlike the tile's watches it counts towards "Braucht dich": a draft
waits for the person (check, finalise, send in KiGis), not for a customer. The person may hide
one ("Ausblenden"); it stays hidden while KiGis lists it as a draft. Preview and sending after
approval live in ``jeeves.orchestration.kigis_drafts`` (ADR 0058).

The ``sentry`` watch lists unresolved Sentry issues (``search_issues``). A Sentry notice keeps the
issue's short id and project in ``Notice.data``; from there the person can ask the skill
``sentry-to-agira`` to analyse the error and propose an Agira issue
(``jeeves.orchestration.sentry``). The watch itself never starts a model call.

The ``house`` and ``house-updates`` watches (ADR 0100) read Home Assistant through its MCP
server (``ha-mcp``): problem sensors that are on and a failed or stale backup count towards
"Braucht dich"; available updates are a board watch shown in the briefing and on the house
page. They need two read calls each, so they collect by code (``Watch.collect`` in
``jeeves.orchestration.house``) instead of parsing one answer.

A watch is skipped silently while its connection is missing or disabled or its tool is not
classified as read, so an unconfigured watch costs nothing and leaves no audit noise. A failed
call keeps the existing notices: only a successful answer may resolve one, and only a complete
one (no next page). Every attempt of a configured watch is recorded per watch in
``freshness`` (last attempt, last complete success, count, completeness, a safe error code),
so the tiles can say how old their data is (ADR 0113).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlparse

from django.db import transaction
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.core.principal import principal
from jeeves.skills.models import SkillRun

from . import freshness
from .models import Notice, SourceSync, Task

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NoticeData:
    key: str
    title: str
    reason: str = ""
    detail: str = ""
    url: str = ""
    links: list[dict] = field(default_factory=list)
    data: dict = field(default_factory=dict)


def _no_arguments(_connection: Connection) -> dict:
    return {}


def _no_entry(_entry: dict, _connection: Connection) -> None:
    """Parser of a watch that collects by itself (``Watch.collect``)."""
    return None


def _house():
    from . import house  # house builds on this module's NoticeData

    return house


@dataclass(frozen=True)
class Watch:
    source: str
    label: str
    connection: str
    tool: str
    # Pure parser: one entry of the answer (and the connection, for links built by code).
    parse: Callable[[dict, Connection], NoticeData | None]
    # Arguments for the read tool, built by code from the connection's configuration.
    arguments: Callable[[Connection], dict] = _no_arguments
    # Key of the list in an answer that wraps it in an object (e.g. Sentry's ``issues``).
    list_key: str = ""
    # Key of the next-page cursor. While the answer says there is more, notices it did not list
    # are kept: a partial list is not the truth about what is gone.
    cursor_key: str = ""
    # False: a board watch. Its notices feed a dashboard tile, never "Braucht dich".
    needs_you: bool = True
    # For a source that needs more than one read call (Home Assistant, ADR 0100): code that
    # returns ``(notices, complete)``, or ``None`` when a call failed (nothing is resolved
    # then). Replaces ``parse``/``list_key``/``cursor_key``.
    collect: Callable[[Connection, object], tuple[list[NoticeData], bool] | None] | None = None
    # Further read tools ``collect`` calls; each must be classified as read like ``tool``.
    also_tools: tuple[str, ...] = ()

    @property
    def tools(self) -> tuple[str, ...]:
        return (self.tool, *self.also_tools)


def _link(value, limit: int = 500) -> str:
    """Only plain http(s) URLs leave a source; anything else is dropped. The default limit
    fits a stored notice URL; a link that is only redirected to may be longer."""
    if not isinstance(value, str) or len(value) > limit:
        return ""
    parsed = urlparse(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else ""


def _text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if value not in (None, "") else ""


def parse_agira_queue_case(case: dict, _connection: Connection | None = None) -> NoticeData | None:
    """One case of Agira's ``list_agent_queue_attention`` ("Überprüfen", "Merge fehlt")."""
    job_id, state = case.get("job_id"), case.get("state")
    if not isinstance(job_id, int) or not isinstance(state, str) or not state:
        return None
    item = case.get("item") if isinstance(case.get("item"), dict) else {}
    project = case.get("project") if isinstance(case.get("project"), dict) else {}
    title = _text(item.get("title"), 300) or f"Agent-Queue-Job #{job_id}"
    detail = " · ".join(
        part
        for part in (
            f"Item #{item['id']}" if isinstance(item.get("id"), int) else "",
            _text(project.get("name"), 100),
            _text(case.get("column_label"), 40),
        )
        if part
    )
    links = []
    pr_url, pr_number = _link(case.get("pr_url")), case.get("pr_number")
    if pr_url:
        label = f"PR #{pr_number}" if isinstance(pr_number, int) else "PR"
        links.append({"label": label, "url": pr_url})
    item_url = _link(item.get("url"))
    if item_url and isinstance(item.get("id"), int):
        links.append({"label": f"Item #{item['id']}", "url": item_url})
    return NoticeData(
        key=f"{job_id}:{state}"[:200],
        title=title,
        reason=_text(case.get("reason"), 120),
        detail=detail[:300],
        url=_link(case.get("job_url")),
        links=links,
        # The item lets a support case show where its issue waits (ADR 0097).
        data={
            "job_id": job_id,
            "item_id": item["id"]
            if isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)
            else None,
            "column": _text(case.get("column"), 20),
            "pr_url": pr_url,
        },
    )


SENTRY_SHORT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
SENTRY_DEFAULTS = {"query": "is:unresolved", "period": "14d", "limit": 25, "sort": "date"}


def _first(mapping: dict, *keys):
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None


def _count(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def parse_sentry_issue(issue: dict, _connection: Connection | None = None) -> NoticeData | None:
    """One issue of Sentry's ``search_issues``.

    Read defensively: Sentry's MCP server has changed field names between versions, so each
    value is looked up under the names it has used (``shortId``/``issueId``, ``permalink``/
    ``url``, ``count``/``occurrences`` …). Without a short id there is no notice.
    """
    short_id = _first(issue, "shortId", "short_id", "issueId", "issue_id")
    if not isinstance(short_id, str) or not SENTRY_SHORT_ID_RE.match(short_id):
        return None
    project = issue.get("project")
    if isinstance(project, dict):
        project_slug = _first(project, "slug", "name")
    else:
        project_slug = project or _first(issue, "projectSlug", "project_slug")
    project_slug = _text(project_slug, 100) if isinstance(project_slug, str) else ""
    title = _text(_first(issue, "title", "metadata_title"), 300) or short_id
    culprit = _text(_first(issue, "culprit", "location"), 200)
    level = _text(_first(issue, "level"), 20)
    events = _count(_first(issue, "count", "occurrences", "eventCount", "events"))
    users = _count(_first(issue, "userCount", "usersImpacted", "users"))
    detail = " · ".join(
        part
        for part in (
            short_id,
            project_slug,
            culprit,
            f"{events}× gesehen" if events is not None else "",
            f"{users} Nutzer" if users else "",
        )
        if part
    )
    url = _link(_first(issue, "permalink", "url", "issueUrl", "webUrl"))
    return NoticeData(
        key=short_id,
        title=title,
        reason=level.capitalize() if level else "Fehler",
        detail=detail[:300],
        url=url,
        data={
            "short_id": short_id,
            "project": project_slug,
            "title": title,
            "culprit": culprit,
            "url": url,
        },
    )


def sentry_arguments(connection: Connection) -> dict:
    """``search_issues`` arguments: defaults plus the connection's optional configuration.

    ``config.organization`` and ``config.project`` narrow the search; ``config.sentry_query``
    and ``config.sentry_period`` replace the default "unresolved, last 14 days". Without an
    organization the MCP URL should be the organization-scoped one (``/mcp/<org>``).
    """
    config = connection.config or {}
    arguments = dict(SENTRY_DEFAULTS)
    if isinstance(config.get("sentry_query"), str) and config["sentry_query"].strip():
        arguments["query"] = config["sentry_query"].strip()
    if isinstance(config.get("sentry_period"), str) and config["sentry_period"].strip():
        arguments["period"] = config["sentry_period"].strip()
    if isinstance(config.get("organization"), str) and config["organization"]:
        arguments["organizationSlug"] = config["organization"]
    if isinstance(config.get("project"), str) and config["project"]:
        arguments["projectSlugOrId"] = config["project"]
    return arguments


KIGIS_UUID_RE = re.compile(r"^[0-9a-fA-F-]{32,36}$")
KIGIS_TASK_NUMBER_RE = re.compile(r"^T-\d{1,8}$")
KIGIS_PAGE = 100  # One page; a longer list keeps unseen notices (``cursor_key``).


def kigis_web_url(connection: Connection | None) -> str:
    """Base URL of the KiGis web app: ``config.web_url``, else the origin of the MCP URL."""
    if connection is None:
        return ""
    config = connection.config or {}
    web_url = _link(config.get("web_url"))
    if web_url:
        return web_url.rstrip("/")
    mcp_url = _link(config.get("url"))
    if mcp_url:
        parsed = urlparse(mcp_url)
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _name(value) -> str:
    return _text(value.get("name"), 100) if isinstance(value, dict) else ""


_REF_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


def _ref_id(value) -> str:
    """The id of a ``{"id", "name"}`` reference (a partner, a project) as text, or ""; matched
    against an entity's identifiers on its page (ADR 0125)."""
    ref = value.get("id") if isinstance(value, dict) else None
    text = str(ref) if isinstance(ref, (str, int)) and not isinstance(ref, bool) else ""
    return text if _REF_ID.match(text) else ""


def _iso_date(value) -> str:
    if not isinstance(value, str):
        return ""
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return ""


def _amount(value) -> str:
    """A money amount as a plain decimal string ("727.40"), or "" if it is none."""
    if isinstance(value, bool) or value in (None, ""):
        return ""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ""
    return str(amount.quantize(Decimal("0.01"))) if amount.is_finite() else ""


CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def currency_code(value) -> str:
    """An ISO 4217 code ("eur " -> "EUR"), or "" if the value is none or no code.

    Never defaults to EUR: KiGis sends ``waehrung`` on every invoice, so a missing one is a
    case to flag, not to guess (ADR 0112).
    """
    code = value.strip().upper() if isinstance(value, str) else ""
    return code if CURRENCY_RE.match(code) else ""


def currency_label(code: str) -> str:
    """How a normalized code is shown next to an amount: "€" for EUR, the code otherwise."""
    return "€" if code == "EUR" else code


def parse_kigis_invoice(entry: dict, connection: Connection | None = None) -> NoticeData | None:
    """One open outgoing invoice of KiGis' ``belege_suchen`` (``offen=true``)."""
    beleg_id, number = entry.get("id"), entry.get("nummer")
    if not isinstance(beleg_id, str) or not KIGIS_UUID_RE.match(beleg_id):
        return None
    if entry.get("typ") not in ("rechnung", "korrektur") or entry.get("offen") is False:
        return None
    number = _text(number, 40) or beleg_id[:8]
    partner = _name(entry.get("partner"))
    subject = _text(entry.get("betreff"), 200)
    base = kigis_web_url(connection)
    url = f"{base}/admin/verkauf/beleg/{quote(beleg_id)}/change/" if base else ""
    return NoticeData(
        key=beleg_id,
        title=f"{number} · {partner}" if partner else number,
        reason=_text(entry.get("zahlstatus"), 40),
        detail=" · ".join(p for p in (subject, _name(entry.get("projekt"))) if p)[:300],
        url=url,
        data={
            "number": number,
            "partner": partner,
            "partner_id": _ref_id(entry.get("partner")),
            "open_amount": _amount(entry.get("offener_betrag"))
            or _amount(entry.get("summe_brutto")),
            "currency": currency_code(entry.get("waehrung")),
            "due": _iso_date(entry.get("faellig_am")),
            "payment": _text(entry.get("zahlstatus"), 20),
        },
    )


def parse_kigis_task(entry: dict, connection: Connection | None = None) -> NoticeData | None:
    """One open task of KiGis' ``aufgaben_suchen`` (a read-only signal, ADR 0046)."""
    task_id, number = entry.get("id"), entry.get("nummer")
    if not isinstance(task_id, str) or not KIGIS_UUID_RE.match(task_id):
        return None
    if not isinstance(number, str) or not KIGIS_TASK_NUMBER_RE.match(number):
        return None
    if entry.get("status") in ("erledigt", "verworfen"):
        return None
    base = kigis_web_url(connection)
    priority = _count(entry.get("prioritaet"))
    return NoticeData(
        key=task_id,
        title=_text(entry.get("titel"), 300) or number,
        reason=_text(entry.get("status"), 20),
        detail=" · ".join(
            p for p in (number, _name(entry.get("projekt")) or _name(entry.get("partner"))) if p
        )[:300],
        url=f"{base}/aufgaben/{quote(number)}/" if base else "",
        data={
            "number": number,
            "status": _text(entry.get("status"), 20),
            "priority": priority,
            "due": _iso_date(entry.get("faellig_am")),
            "partner_id": _ref_id(entry.get("partner")),
        },
    )


def _euro(amount: str) -> str:
    """ "1234.50" -> "1.234,50" for display in a notice's detail line."""
    whole, _, cents = amount.partition(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return f"{sign}{'.'.join(groups)},{cents or '00'}"


def parse_kigis_draft(entry: dict, connection: Connection | None = None) -> NoticeData | None:
    """One outgoing invoice of KiGis' ``belege_suchen`` that is still a draft (ADR 0054).

    A draft has no number yet; the notice names the customer, date and amount instead. An
    import that waits for its check (``import_status=zu_pruefen``) is a draft too and says so.
    """
    beleg_id = entry.get("id")
    if not isinstance(beleg_id, str) or not KIGIS_UUID_RE.match(beleg_id):
        return None
    if entry.get("typ") not in ("rechnung", "korrektur") or entry.get("status") != "entwurf":
        return None
    kind = "Korrekturentwurf" if entry.get("typ") == "korrektur" else "Rechnungsentwurf"
    partner = _name(entry.get("partner"))
    number = _text(entry.get("nummer"), 40)
    invoice_date = _iso_date(entry.get("belegdatum"))
    amount = _amount(entry.get("summe_brutto"))
    currency = currency_code(entry.get("waehrung"))
    contract = entry.get("vertrag") if isinstance(entry.get("vertrag"), dict) else {}
    contract_number = _text(contract.get("nummer"), 40)
    to_check = entry.get("import_status") == "zu_pruefen"
    base = kigis_web_url(connection)
    detail = " · ".join(
        p
        for p in (
            "vom " + date.fromisoformat(invoice_date).strftime("%d.%m.%Y") if invoice_date else "",
            f"{_euro(amount)} {currency_label(currency) or 'Währung fehlt'}" if amount else "",
            f"Vertrag {contract_number}" if contract_number else "",
            _text(entry.get("betreff"), 200),
        )
        if p
    )
    return NoticeData(
        key=beleg_id,
        title=" · ".join(p for p in (number or kind, partner) if p),
        reason="Import prüfen" if to_check else "Entwurf",
        detail=detail[:300],
        url=f"{base}/admin/verkauf/beleg/{quote(beleg_id)}/change/" if base else "",
        data={
            "number": number,
            "partner": partner,
            "date": invoice_date,
            "amount": amount,
            "currency": currency,
            "contract": contract_number,
            "to_check": to_check,
        },
    )


def kigis_draft_arguments(_connection: Connection) -> dict:
    return {"typ": "rechnung", "status": "entwurf", "limit": KIGIS_PAGE}


def kigis_invoice_arguments(_connection: Connection) -> dict:
    return {"offen": True, "limit": KIGIS_PAGE}


def kigis_task_arguments(connection: Connection) -> dict:
    """Open tasks assigned to the person; ``config.kigis_tasks_assigned`` may widen it."""
    assigned = (connection.config or {}).get("kigis_tasks_assigned", "ich")
    arguments = {"limit": KIGIS_PAGE}
    if isinstance(assigned, str) and assigned.strip():
        arguments["zugewiesen"] = assigned.strip()[:60]
    return arguments


AGIRA_STATUSES = frozenset(
    ("Inbox", "Backlog", "Working", "Integrated", "Testing", "Review", "ReadyForRelease", "Closed")
)
AGIRA_JOB_COLUMNS = frozenset(("queued", "running"))
AGIRA_PAGE = 200  # One page; a longer list keeps unseen notices (``cursor_key``).
AGIRA_CLOSED_DAYS = 7


def _iso_datetime(value) -> str:
    """An ISO timestamp as given, if it parses; else ""."""
    if not isinstance(value, str) or len(value) > 40:
        return ""
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return ""
    return value


def _agira_item(entry: dict, *, closed: bool) -> NoticeData | None:
    item_id, status = entry.get("id"), entry.get("status")
    if not isinstance(item_id, int) or isinstance(item_id, bool) or status not in AGIRA_STATUSES:
        return None
    if (status == "Closed") is not closed:
        return None
    project = _name(entry.get("project"))
    item_type = _name(entry.get("type"))
    return NoticeData(
        key=str(item_id),
        title=_text(entry.get("title"), 300) or f"Item #{item_id}",
        reason=_text(entry.get("status_name"), 40) or status,
        detail=" · ".join(p for p in (f"#{item_id}", project, item_type) if p)[:300],
        url=_link(entry.get("url")),
        data={
            "id": item_id,
            "status": status,
            "project": project,
            "project_id": _ref_id(entry.get("project")),
            "type": item_type,
            "updated_at": _iso_datetime(entry.get("updated_at")),
            "closed_at": _iso_datetime(entry.get("closed_at")),
        },
    )


def parse_agira_item(entry: dict, _connection: Connection | None = None) -> NoticeData | None:
    """One open issue of Agira's ``list_items_overview`` (``state=open``)."""
    return _agira_item(entry, closed=False)


def parse_agira_closed_item(
    entry: dict, _connection: Connection | None = None
) -> NoticeData | None:
    """One recently closed issue of Agira's ``list_items_overview`` (``state=closed``)."""
    return _agira_item(entry, closed=True)


def parse_agira_job(entry: dict, _connection: Connection | None = None) -> NoticeData | None:
    """One queued or running job of Agira's ``list_agent_queue_active``."""
    job_id, column = entry.get("job_id"), entry.get("column")
    if not isinstance(job_id, int) or isinstance(job_id, bool) or column not in AGIRA_JOB_COLUMNS:
        return None
    item = entry.get("item") if isinstance(entry.get("item"), dict) else {}
    item_id = item.get("id") if isinstance(item.get("id"), int) else None
    provider = _text(entry.get("provider"), 20)
    model = _text(entry.get("model"), 20)
    links = []
    pr_url, pr_number = _link(entry.get("pr_url")), entry.get("pr_number")
    if pr_url:
        links.append(
            {"label": f"PR #{pr_number}" if isinstance(pr_number, int) else "PR", "url": pr_url}
        )
    item_url = _link(item.get("url"))
    if item_url and item_id is not None:
        links.append({"label": f"Item #{item_id}", "url": item_url})
    return NoticeData(
        key=str(job_id),
        title=_text(item.get("title"), 300) or f"Agent-Queue-Job #{job_id}",
        reason=_text(entry.get("status"), 40),
        detail=" · ".join(
            p
            for p in (
                f"#{item_id}" if item_id is not None else "",
                _name(entry.get("project")),
                " ".join(p for p in (provider, model) if p),
            )
            if p
        )[:300],
        url=_link(entry.get("job_url")),
        links=links,
        data={
            "job_id": job_id,
            "column": column,
            "status": _text(entry.get("status"), 20),
            "kind": _text(entry.get("kind"), 20),
            "item_id": item_id,
            "long_running": entry.get("long_running") is True,
            "created_at": _iso_datetime(entry.get("created_at")),
            "started_at": _iso_datetime(entry.get("started_at")),
            "limit_reset_at": _iso_datetime(entry.get("limit_reset_at")),
        },
    )


def agira_open_arguments(_connection: Connection) -> dict:
    return {"state": "open", "limit": AGIRA_PAGE}


def agira_closed_arguments(_connection: Connection) -> dict:
    return {"state": "closed", "days": AGIRA_CLOSED_DAYS, "limit": AGIRA_PAGE}


WATCHES: tuple[Watch, ...] = (
    Watch(
        source="agira-queue",
        label="Agira Agent Queue",
        connection="agira",
        tool="list_agent_queue_attention",
        parse=parse_agira_queue_case,
    ),
    Watch(
        source="agira-jobs",
        label="Agira Agent Queue (läuft)",
        connection="agira",
        tool="list_agent_queue_active",
        parse=parse_agira_job,
        needs_you=False,
    ),
    Watch(
        source="agira-items",
        label="Agira Issues",
        connection="agira",
        tool="list_items_overview",
        parse=parse_agira_item,
        arguments=agira_open_arguments,
        list_key="items",
        cursor_key="truncated",
        needs_you=False,
    ),
    Watch(
        source="agira-closed",
        label="Agira geschlossen",
        connection="agira",
        tool="list_items_overview",
        parse=parse_agira_closed_item,
        arguments=agira_closed_arguments,
        list_key="items",
        cursor_key="truncated",
        needs_you=False,
    ),
    Watch(
        source="sentry",
        label="Sentry",
        connection="sentry",
        tool="search_issues",
        parse=parse_sentry_issue,
        arguments=sentry_arguments,
        list_key="issues",
    ),
    Watch(
        source="kigis-invoices",
        label="KiGis Rechnungen",
        connection="kigis",
        tool="belege_suchen",
        parse=parse_kigis_invoice,
        arguments=kigis_invoice_arguments,
        list_key="eintraege",
        cursor_key="naechster_cursor",
        needs_you=False,
    ),
    Watch(
        source="kigis-drafts",
        label="KiGis Rechnungsentwürfe",
        connection="kigis",
        tool="belege_suchen",
        parse=parse_kigis_draft,
        arguments=kigis_draft_arguments,
        list_key="eintraege",
        cursor_key="naechster_cursor",
    ),
    Watch(
        source="kigis-tasks",
        label="KiGis Aufgaben",
        connection="kigis",
        tool="aufgaben_suchen",
        parse=parse_kigis_task,
        arguments=kigis_task_arguments,
        list_key="eintraege",
        cursor_key="naechster_cursor",
        needs_you=False,
    ),
    # Home Assistant (ADR 0100): only what is wrong in the house, read by code.
    Watch(
        source="house",
        label="Haus",
        connection="homeassistant",
        tool="ha_search",
        parse=_no_entry,
        collect=lambda connection, user: _house().collect_problems(connection, user),
        also_tools=("ha_get_state",),
    ),
    Watch(
        source="house-updates",
        label="Haus-Updates",
        connection="homeassistant",
        tool="ha_search",
        parse=_no_entry,
        collect=lambda connection, user: _house().collect_updates(connection, user),
        also_tools=("ha_get_state",),
        needs_you=False,
    ),
)

# Sources whose notices feed a dashboard tile instead of "Braucht dich".
BOARD_SOURCES = frozenset(w.source for w in WATCHES if not w.needs_you)


# Notices Jeeves raises about itself (no watch, no tool): source -> label.
INTERNAL_SOURCES = {"backup": "Datensicherung", "health": "Jeeves selbst"}


def source_label(source: str) -> str:
    if source in INTERNAL_SOURCES:
        return INTERNAL_SOURCES[source]
    return next((w.label for w in WATCHES if w.source == source), source)


def entries(result: ToolResult, list_key: str = "") -> list:
    """Consumers that only iterate items treat unreadable results as no items."""
    return _read_entries(result, list_key) or []


def _read_entries(result: ToolResult, list_key: str) -> list | None:
    """The list a tool returned: structured ``result`` first, else JSON text blocks.

    With ``list_key``, an object that holds the list under that key is unwrapped
    (``{"issues": [...]}``), in the structured answer as in a text block.
    """
    structured = result.structured
    if isinstance(structured, dict):
        if list_key and isinstance(structured.get(list_key), list):
            return structured[list_key]
        if isinstance(structured.get("result"), list):
            return structured["result"]
        inner = structured.get("result")
        if list_key and isinstance(inner, dict) and isinstance(inner.get(list_key), list):
            return inner[list_key]
    items: list = []
    readable = False
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, list):
            readable = True
            items.extend(value)
        elif isinstance(value, dict):
            readable = True
            if list_key and isinstance(value.get(list_key), list):
                items.extend(value[list_key])
            else:
                items.append(value)
    return items if readable else None


def has_more(result: ToolResult, cursor_key: str) -> bool:
    """Whether the answer names a next page under ``cursor_key``."""
    if not cursor_key:
        return False
    objects = []
    if isinstance(result.structured, dict):
        objects.append(result.structured)
        if isinstance(result.structured.get("result"), dict):
            objects.append(result.structured["result"])
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
    return any(obj.get(cursor_key) for obj in objects)


def _callable_read_tool(watch: Watch) -> Connection | None:
    connection = Connection.objects.filter(slug=watch.connection, enabled=True).first()
    if connection is None:
        return None
    for name in watch.tools:
        tool = Tool.objects.filter(connection=connection, name=name).first()
        if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
            return None
    return connection


def watch_ready(watch: Watch) -> bool:
    """Whether a watch would call its tool now (connection active, tool classified as read)."""
    return _callable_read_tool(watch) is not None


REOPENED_KEY = "reopened_at"


def reopened_at(data) -> datetime | None:
    """When the source brought the case back, from ``Notice.data``; ``None`` if it never did."""
    value = (data or {}).get(REOPENED_KEY)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def apply(
    watch: Watch, found: list[NoticeData], *, on_behalf_of, complete: bool = True
) -> tuple[int, int]:
    """Store what the source lists now. Returns (newly opened, resolved).

    With ``complete=False`` (the source has more pages) nothing is resolved."""
    now = timezone.now()
    opened = 0
    with transaction.atomic():
        keys = []
        for data in found:
            keys.append(data.key)
            # Locked: a dismissal committed meanwhile must not be overwritten by the save below.
            notice, created = Notice.objects.select_for_update().get_or_create(
                source=watch.source,
                key=data.key,
                defaults={"on_behalf_of": on_behalf_of, "last_seen_at": now, "title": data.title},
            )
            reopened = notice.resolved_at is not None
            opened += created or reopened
            previous_reopen = (notice.data or {}).get(REOPENED_KEY)
            notice.title = data.title
            notice.reason = data.reason
            notice.detail = data.detail
            notice.url = data.url
            notice.links = data.links
            notice.data = data.data
            # When it came back, kept across polls: work started before cannot dismiss it.
            if reopened:
                notice.data = {**data.data, REOPENED_KEY: now.isoformat()}
            elif previous_reopen:
                notice.data = {**data.data, REOPENED_KEY: previous_reopen}
            notice.last_seen_at = now
            if reopened:
                notice.dismissed_at = None  # back after being resolved: a new situation
            notice.resolved_at = None
            notice.save()
        resolved = 0
        if complete:
            # Lock the notices a worker may be dismissing, so it sees the resolution.
            stale = Notice.objects.select_for_update().filter(
                source=watch.source, resolved_at__isnull=True
            )
            resolved = Notice.objects.filter(
                pk__in=[n.pk for n in stale.exclude(key__in=keys)]
            ).update(resolved_at=now)
    return opened, resolved


def poll_watch(watch: Watch, *, on_behalf_of) -> tuple[int, int] | None:
    connection = _callable_read_tool(watch)
    if connection is None:
        return None
    if watch.collect is not None:
        collected = watch.collect(connection, on_behalf_of)
        if collected is None:
            _failed(watch, "collect_failed")
            return None
        found, complete = collected
        return _store(watch, connection, found, complete, on_behalf_of)
    try:
        result = call_tool(
            connection, watch.tool, watch.arguments(connection), on_behalf_of=on_behalf_of
        )
    except ToolRefused as exc:
        logger.warning("Notice watch %s failed: %s", watch.source, type(exc).__name__)
        _failed(watch, f"refused_{exc.reason}")
        return None
    except McpError as exc:
        logger.warning("Notice watch %s failed: %s", watch.source, type(exc).__name__)
        _failed(watch, exc.error_type or "mcp_error")
        return None
    if result.is_error:
        _failed(watch, "tool_error")
        return None
    raw = _read_entries(result, watch.list_key)
    if raw is None:
        # Only an explicit empty list can clear a snapshot.
        _failed(watch, "unreadable")
        return None
    found = [
        data for data in (watch.parse(e, connection) for e in raw if isinstance(e, dict)) if data
    ]
    if raw and not found:
        # Nothing readable in a non-empty answer: a changed format, not "all done".
        logger.warning("Notice watch %s: no readable entry in %d", watch.source, len(raw))
        _failed(watch, "unreadable")
        return None
    complete = not has_more(result, watch.cursor_key)
    return _store(watch, connection, found, complete, on_behalf_of)


def _failed(watch: Watch, code: str) -> None:
    """Note a failed attempt; the notices stay as they were (ADR 0113)."""
    freshness.record(SourceSync.Kind.WATCH, watch.source, watch.label, error=code)


def _store(watch: Watch, connection: Connection, found, complete: bool, on_behalf_of):
    opened, resolved = apply(watch, found, on_behalf_of=on_behalf_of, complete=complete)
    freshness.record(
        SourceSync.Kind.WATCH, watch.source, watch.label, count=len(found), complete=complete
    )
    if opened or resolved:
        audit.record(
            action="orchestration.notices_synced",
            on_behalf_of=on_behalf_of,
            object_urn=connection.urn,
            details={"source": watch.source, "opened": opened, "resolved": resolved},
        )
    return opened, resolved


def poll_notices() -> None:
    user = principal()
    for watch in WATCHES:
        poll_watch(watch, on_behalf_of=user)


def raise_internal(
    source: str, key: str, *, title: str, reason: str, detail: str, on_behalf_of, url: str = ""
):
    """Open (or refresh) a notice about Jeeves itself, e.g. a failed backup (ADR 0044).

    Same lifecycle as a watched notice: it stays until ``resolve_internal`` is called for its
    source, and a dismissed notice comes back only after it had been resolved.
    """
    if source not in INTERNAL_SOURCES:
        raise ValueError(source)
    now = timezone.now()
    with transaction.atomic():
        notice, _created = Notice.objects.select_for_update().get_or_create(
            source=source,
            key=key,
            defaults={"on_behalf_of": on_behalf_of, "last_seen_at": now, "title": title},
        )
        if notice.resolved_at is not None:
            notice.dismissed_at = None  # back after being resolved: a new situation
            notice.first_seen_at = now
        notice.title = title
        notice.reason = reason
        notice.detail = detail
        notice.url = url
        notice.last_seen_at = now
        notice.resolved_at = None
        notice.save()
    return notice


def resolve_internal(source: str, keys=None) -> int:
    """Resolve the open notices of an internal source; with ``keys`` only those."""
    if source not in INTERNAL_SOURCES:
        raise ValueError(source)
    notices = Notice.objects.filter(source=source, resolved_at__isnull=True)
    if keys is not None:
        notices = notices.filter(key__in=list(keys))
    return notices.update(resolved_at=timezone.now())


SENTRY_SKILL = "sentry-to-agira"
KIGIS_SEND_SKILL = "kigis-invoice-send"
# Proposals in these states hold a KiGis draft; its notice steps back meanwhile (ADR 0058).
KIGIS_SEND_HOLDING = ("pending", "unclear", "approved", "executed")


def kigis_drafts_handled(user) -> set[str]:
    """Document ids of KiGis drafts a send proposal holds (open, approved or executed). Their
    notices step back, so one draft is one entry under "Braucht dich"; a rejected, expired or
    failed proposal brings the notice back."""
    ids = set()
    for actions in Proposal.objects.filter(
        on_behalf_of=user, skill=KIGIS_SEND_SKILL, status__in=KIGIS_SEND_HOLDING
    ).values_list("actions", flat=True):
        for action in actions or []:
            value = (action.get("arguments") or {}).get("beleg_id")
            if isinstance(value, str):
                ids.add(value)
    return ids


def sentry_handled(user) -> set[str]:
    """Sentry short ids already in the person's hands (ADR 0041): an analysis is queued or
    running, or it produced a proposal (open or decided). Their notices step back, so one error
    is one entry under "Braucht dich": the proposal while it is open, nothing once decided.
    When Sentry reopened the issue, only an open proposal, or one analysed or decided since
    then, still holds it: an earlier decision belongs to the old case."""
    running = Task.objects.filter(
        on_behalf_of=user, kind=Task.Kind.SKILL, name=SENTRY_SKILL, status__in=Task.OPEN
    ).values_list("inputs__sentry_issue", flat=True)
    handled = {value for value in running if isinstance(value, str)}
    reopened = {
        key: since
        for key, data in Notice.objects.filter(
            on_behalf_of=user, source="sentry", data__has_key=REOPENED_KEY
        ).values_list("key", "data")
        if (since := reopened_at(data)) is not None
    }
    old_runs = {}  # proposal id -> short id, for runs from before the issue came back
    for short_id, started_at, proposal_urn in (
        SkillRun.objects.filter(on_behalf_of=user, skill=SENTRY_SKILL)
        .exclude(proposal_urn="")
        .values_list("inputs__sentry_issue", "started_at", "proposal_urn")
    ):
        if not isinstance(short_id, str):
            continue
        since = reopened.get(short_id)
        if since is None or started_at >= since:
            handled.add(short_id)
        elif (proposal_id := proposal_urn.rsplit(":", 1)[-1]).isdigit():
            old_runs[int(proposal_id)] = short_id
    for proposal in Proposal.objects.filter(pk__in=old_runs):
        short_id = old_runs[proposal.pk]
        if proposal.status in Proposal.OPEN or (
            proposal.decided_at is not None and proposal.decided_at >= reopened[short_id]
        ):
            handled.add(short_id)
    return handled


def open_notices(user):
    """Notices that wait for the person: not resolved by the source, not dismissed, and (for
    Sentry) not already being handled through an analysis and its proposal."""
    return (
        Notice.objects.filter(
            on_behalf_of=user, resolved_at__isnull=True, dismissed_at__isnull=True
        )
        .exclude(source__in=BOARD_SOURCES)
        .exclude(source="sentry", key__in=sentry_handled(user))
        .exclude(source="kigis-drafts", key__in=kigis_drafts_handled(user))
    )


def board_notices(user, source: str):
    """Open notices of a board watch (e.g. the KiGis tile); never part of "Braucht dich"."""
    if source not in BOARD_SOURCES:
        raise ValueError(source)
    return Notice.objects.filter(on_behalf_of=user, source=source, resolved_at__isnull=True)


def dismiss(notice: Notice, *, by_user) -> Notice:
    """The person says there is nothing to do: the notice leaves "Braucht dich" for good, as
    long as the source keeps listing the case (ADR 0041). Nothing is written to the source."""
    if notice.dismissed_at is None:
        notice.dismissed_at = timezone.now()
        notice.save(update_fields=["dismissed_at"])
        audit.record(
            action="orchestration.notice_dismissed",
            actor_user=by_user,
            on_behalf_of=by_user,
            object_urn=notice.urn,
            details={"source": notice.source},
        )
    return notice
