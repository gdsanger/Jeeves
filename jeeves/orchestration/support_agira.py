"""A support case follows its Agira issue (ADR 0097).

1. **Link**: the case's issue proposal (``support.propose_issue``) creates the issue in Agira.
   Once it ran, code reads the new item's id from the executed action's output
   (``ActionExecution.output["id"]``) and links it to the case (``link_created_issue``). A model
   never names the item. The person may also link an issue that exists already (``link``) or
   remove the link (``unlink``); a case started with an Agira reference follows that item until
   it has its own (``SupportCase.tracked_item``).
2. **Track** (``run``, schedule ``jeeves:support-agira``): code reads each followed item with
   Agira's ``get_item``, only while that tool is classified as *read*, and stores its status on
   the case. A change of status is appended to the case's history with the time Jeeves saw it.
   A failed read keeps the last status and only records why (``agira_error``). Open cases are
   followed, and closed cases as long as their issue is not closed in Agira. No model, no write:
   nothing here changes Agira or the case's drafts. The run stops starting reads once its time
   budget is spent, so it stays within the short cluster timeout.
3. **Show** (``progress``): where the issue is and what it waits for is built by code at display
   time from the stored status and the Agira board watches (``agira-jobs``: a running or queued
   Agent Queue job; ``agira-queue``: a job that waits for the person). A page view never calls
   Agira; "Jetzt abfragen" queues one read for the case.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_q.tasks import async_task

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool

from . import support
from .models import AGIRA_STATUS_LABELS, Notice, SupportCase
from .notices import AGIRA_STATUSES
from .service import OfferError

logger = logging.getLogger(__name__)

CONNECTION = support.AGIRA_CONNECTION
TRACK_TOOL = "get_item"
JOB_TRACK_ONE = "jeeves.orchestration.jobs.track_support_agira_case"
CLOSED = "Closed"
HISTORY_MAX = 30
TITLE_MAX = 300

STATUS_LABELS = AGIRA_STATUS_LABELS
# Where the issue stands, by its Agira status, and who has the next move.
STAGES = {
    "Inbox": (_("Liegt in der Inbox und wartet darauf, eingeordnet zu werden."), "agira"),
    "Backlog": (_("Eingeplant, aber noch nicht begonnen."), "agira"),
    "Working": (_("Wird gerade umgesetzt."), "agira"),
    "Review": (_("Wartet auf Klärung: eine Frage zum Issue ist offen."), "you"),
    "Integrated": (_("Im Epic-Branch integriert, wartet auf den Merge des Epics."), "agira"),
    "Testing": (_("Umgesetzt. Wartet auf Test und Release."), "agira"),
    "ReadyForRelease": (_("Bereit für das nächste Release."), "agira"),
    "Closed": (_("Erledigt und in Agira geschlossen."), "done"),
}
# Statuses after which the customer can usually get an answer.
DONE_STATUSES = frozenset(("Testing", "ReadyForRelease", "Closed"))


# Linking


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _reset_tracking(case: SupportCase) -> None:
    case.agira_title = ""
    case.agira_status = ""
    case.agira_status_since = None
    case.agira_updated_at = None
    case.agira_checked_at = None
    case.agira_error = ""
    case.agira_history = []


TRACKING_FIELDS = [
    "agira_title",
    "agira_status",
    "agira_status_since",
    "agira_updated_at",
    "agira_checked_at",
    "agira_error",
    "agira_history",
]


def _created_output(case: SupportCase) -> dict | None:
    """Output of the case's executed issue action, ``None`` until it ran successfully."""
    proposal = support.issue_proposal(case)
    if (
        proposal is None
        or proposal.skill != support.ISSUE_SKILL
        or proposal.run_urn != str(case.urn)
        or proposal.status != Proposal.Status.EXECUTED
    ):
        return None
    execution = ActionExecution.objects.filter(
        proposal=proposal, index=0, status=ActionExecution.Status.OK
    ).first()
    if execution is None or not isinstance(execution.output, dict):
        return None
    return execution.output


def created_item(case: SupportCase) -> int | None:
    """The id of the Agira item the case's issue proposal created, read from the executed
    ``create_item`` action's output. ``None`` until the proposal ran successfully."""
    output = _created_output(case)
    return _positive_int(output.get("id")) if output else None


def created_github_issue(case: SupportCase) -> tuple[str, str] | None:
    """``("owner/repo#n", url)`` of the GitHub issue the case's proposal created (ADR 0106),
    read from the executed ``create_issue`` action's output."""
    from jeeves.connections.github import valid_repo

    output = _created_output(case)
    if not output:
        return None
    repo, number = output.get("repo"), _positive_int(output.get("number"))
    if not valid_repo(repo) or number is None:
        return None
    url = str(output.get("url") or "")
    if not url.startswith(f"https://github.com/{repo}/issues/"):
        url = f"https://github.com/{repo}/issues/{number}"
    return f"{repo}#{number}", url[:500]


def _link_github(case: SupportCase) -> bool:
    found = created_github_issue(case)
    if found is None:
        return False
    with transaction.atomic():
        locked = SupportCase.objects.select_for_update().get(pk=case.pk)
        if locked.agira_issue or locked.github_issue:
            return False
        locked.github_issue, locked.github_issue_url = found
        locked.save(update_fields=["github_issue", "github_issue_url", "updated_at"])
        audit.record(
            action="orchestration.support_github_linked",
            on_behalf_of=locked.on_behalf_of,
            object_urn=locked.urn,
            details={"origin": "created"},
        )
    case.refresh_from_db()
    return True


def link_created_issue(case: SupportCase) -> bool:
    """Link the issue the case's own proposal created. Never over a link the person set."""
    if case.agira_issue or case.github_issue or not case.issue_proposal_urn:
        return False
    if _link_github(case):
        return True
    item_id = created_item(case)
    if item_id is None:
        return False
    with transaction.atomic():
        locked = SupportCase.objects.select_for_update().get(pk=case.pk)
        if locked.agira_issue:
            return False
        locked.agira_issue = item_id
        locked.agira_issue_origin = SupportCase.AgiraOrigin.CREATED
        _reset_tracking(locked)
        locked.save(update_fields=["agira_issue", "agira_issue_origin", *TRACKING_FIELDS])
        audit.record(
            action="orchestration.support_agira_linked",
            on_behalf_of=locked.on_behalf_of,
            object_urn=locked.urn,
            details={"item": item_id, "origin": "created"},
        )
    case.refresh_from_db()
    return True


def link_created_issues() -> int:
    """Link every case whose issue proposal has run but which has no issue yet (code only)."""
    linked = 0
    pending = SupportCase.objects.filter(agira_issue__isnull=True, github_issue="").exclude(
        issue_proposal_urn=""
    )
    for case in pending:
        linked += link_created_issue(case)
    return linked


def link(case: SupportCase, item_id, *, by_user) -> SupportCase:
    """The person links an Agira issue that exists already. Its status is read by the next run."""
    item_id = _positive_int(item_id)
    if item_id is None:
        raise OfferError("Die Agira-Nummer ist ungültig.", reason="invalid_agira_item")
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if case.agira_issue == item_id:
            return case
        case.agira_issue = item_id
        case.agira_issue_origin = SupportCase.AgiraOrigin.LINKED
        _reset_tracking(case)
        case.save(update_fields=["agira_issue", "agira_issue_origin", *TRACKING_FIELDS])
        audit.record(
            action="orchestration.support_agira_linked",
            actor_user=by_user,
            on_behalf_of=case.on_behalf_of,
            object_urn=case.urn,
            details={"item": item_id, "origin": "linked"},
        )
    queue_track(case)
    return case


def unlink(case: SupportCase, *, by_user) -> SupportCase:
    """Remove the case's own issue. Agira is not touched; a reference the person gave stays."""
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if not case.agira_issue:
            return case
        item_id = case.agira_issue
        case.agira_issue = None
        case.agira_issue_origin = SupportCase.AgiraOrigin.NONE
        _reset_tracking(case)
        case.save(update_fields=["agira_issue", "agira_issue_origin", *TRACKING_FIELDS])
        audit.record(
            action="orchestration.support_agira_unlinked",
            actor_user=by_user,
            on_behalf_of=case.on_behalf_of,
            object_urn=case.urn,
            details={"item": item_id},
        )
    if case.tracked_item:
        queue_track(case)
    return case


# Tracking


def read_tool_connection() -> Connection | None:
    """The Agira connection, if ``get_item`` may be called now as a read."""
    connection = Connection.objects.filter(slug=CONNECTION, enabled=True).first()
    if connection is None:
        return None
    tool = Tool.objects.filter(connection=connection, name=TRACK_TOOL).first()
    if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
        return None
    return connection


def _payload(result: ToolResult) -> dict:
    data = result.structured
    if not isinstance(data, dict):
        data = {}
        for text in result.texts:
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                data = parsed
                break
    if set(data) == {"result"} and isinstance(data["result"], dict):
        data = data["result"]
    return data


def _when(value) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if timezone.is_aware(moment) else None


def parse_item(data: dict, item_id: int) -> dict | None:
    """The fields Jeeves keeps of Agira's ``get_item`` answer, or ``None`` if unreadable."""
    if not isinstance(data, dict) or data.get("id") != item_id:
        return None
    status = data.get("status")
    if status not in AGIRA_STATUSES:
        return None
    title = data.get("title")
    return {
        "status": status,
        "title": " ".join(str(title).split())[:TITLE_MAX] if title else "",
        "updated_at": _when(data.get("updated_at")),
    }


def _record_error(case: SupportCase, error: str) -> None:
    SupportCase.objects.filter(pk=case.pk).update(
        agira_error=error[:40], agira_checked_at=timezone.now()
    )


def track(case: SupportCase, *, connection: Connection) -> bool:
    """Read the followed item once and store its status. Returns whether the status changed."""
    item_id = case.tracked_item
    if item_id is None:
        return False
    try:
        result = call_tool(
            connection, TRACK_TOOL, {"item_id": item_id}, on_behalf_of=case.on_behalf_of
        )
    except ToolRefused as exc:
        _record_error(case, exc.reason or "refused")
        return False
    except McpError as exc:
        logger.warning("Agira read for support case %s failed: %s", case.pk, type(exc).__name__)
        _record_error(case, exc.error_type or "mcp_error")
        return False
    if result.is_error:
        _record_error(case, "not_found")
        return False
    item = parse_item(_payload(result), item_id)
    if item is None:
        _record_error(case, "unreadable")
        return False
    now = timezone.now()
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if case.tracked_item != item_id:
            return False  # the link changed while Agira answered
        changed = item["status"] != case.agira_status
        if changed:
            history = list(case.agira_history or [])
            history.append({"status": item["status"], "at": now.isoformat()})
            case.agira_history = history[-HISTORY_MAX:]
            case.agira_status = item["status"]
            case.agira_status_since = now
        case.agira_title = item["title"]
        case.agira_updated_at = item["updated_at"]
        case.agira_checked_at = now
        case.agira_error = ""
        case.save(update_fields=TRACKING_FIELDS)
        if changed:
            audit.record(
                action="orchestration.support_agira_status",
                on_behalf_of=case.on_behalf_of,
                object_urn=case.urn,
                details={"item": item_id, "status": item["status"]},
            )
    return changed


def followed_cases():
    """Cases whose issue Jeeves keeps reading: open cases, and closed cases until their issue is
    closed in Agira (at most ``JEEVES_SUPPORT_AGIRA_DAYS`` after their last change)."""
    since = timezone.now() - timedelta(days=settings.JEEVES_SUPPORT_AGIRA_DAYS)
    has_item = Q(agira_issue__isnull=False) | Q(agira_item__isnull=False)
    still_moving = Q(status__in=SupportCase.OPEN) | (
        ~Q(agira_status=CLOSED) & Q(updated_at__gte=since)
    )
    return SupportCase.objects.filter(has_item & still_moving)


def run(*, clock=time) -> dict:
    """Schedule ``jeeves:support-agira``: link created issues, then read the followed items,
    the longest unread first, until the time budget is spent."""
    linked = link_created_issues()
    connection = read_tool_connection()
    if connection is None:
        return {"linked": linked, "read": 0, "changed": 0}
    started = clock.monotonic()
    read = changed = 0
    cases = followed_cases().order_by("agira_checked_at", "pk")[
        : settings.JEEVES_SUPPORT_AGIRA_BATCH
    ]
    for case in cases:
        if clock.monotonic() - started > settings.JEEVES_SUPPORT_AGIRA_BUDGET_SECONDS:
            break
        changed += track(case, connection=connection)
        read += 1
    return {"linked": linked, "read": read, "changed": changed}


def track_one(case_id: int) -> None:
    """One read for one case, queued by the person's "Jetzt abfragen"."""
    case = SupportCase.objects.filter(pk=case_id).first()
    if case is None:
        return
    link_created_issue(case)
    connection = read_tool_connection()
    if connection is not None:
        track(case, connection=connection)


def queue_track(case: SupportCase) -> None:
    transaction.on_commit(lambda pk=case.pk: async_task(JOB_TRACK_ONE, pk))


def refresh(case: SupportCase, *, by_user) -> SupportCase:
    """The person asks for the current status now: one read is queued."""
    if not case.tracked_item and not case.issue_proposal_urn:
        raise OfferError("Der Fall ist mit keinem Agira-Issue verknüpft.", reason="no_agira_item")
    if read_tool_connection() is None:
        raise OfferError(
            "Agira get_item ist nicht als lesend eingestuft.", reason="agira_not_readable"
        )
    queue_track(case)
    return case


# Display


def _job_of(notices, item_id: int) -> Notice | None:
    for notice in notices:
        if (notice.data or {}).get("item_id") == item_id:
            return notice
    return None


def _item_url(user, item_id: int) -> str:
    notice = (
        Notice.objects.filter(
            on_behalf_of=user, source__in=("agira-items", "agira-closed"), key=str(item_id)
        )
        .order_by("-last_seen_at")
        .first()
    )
    if notice is not None and notice.url:
        return notice.url
    for notice in Notice.objects.filter(
        on_behalf_of=user, source__in=("agira-jobs", "agira-queue"), resolved_at__isnull=True
    ):
        if (notice.data or {}).get("item_id") == item_id:
            for entry in notice.links or []:
                if entry.get("label") == f"Item #{item_id}" and entry.get("url"):
                    return entry["url"]
    return ""


def progress(case: SupportCase) -> dict | None:
    """Where the case's issue stands and what it waits for, built by code from stored data.

    ``None`` if the case follows no issue. ``waiting_on`` is ``you`` (a question or a queue job
    waits for the person), ``agent`` (an Agent Queue job runs or waits), ``agira`` (the next step
    is in Agira), ``done`` or ``unknown`` (not read yet).
    """
    item_id = case.tracked_item
    if item_id is None:
        return None
    user = case.on_behalf_of
    status = case.agira_status
    text, waiting_on = STAGES.get(status, (_("Noch nicht aus Agira gelesen."), "unknown"))
    job_text, job_url, pr_url = "", "", ""
    open_notices = Notice.objects.filter(on_behalf_of=user, resolved_at__isnull=True)
    attention = _job_of(
        open_notices.filter(source="agira-queue", dismissed_at__isnull=True), item_id
    )
    active = _job_of(open_notices.filter(source="agira-jobs"), item_id)
    if attention is not None and status != CLOSED:
        waiting_on = "you"
        job_text = _("Die Agent Queue wartet auf dich: %(reason)s") % {
            "reason": attention.reason or attention.detail
        }
        job_url = attention.url
        pr_url = (attention.data or {}).get("pr_url", "")
    elif active is not None and status != CLOSED:
        data = active.data or {}
        waiting_on = "agent"
        if data.get("column") == "running":
            job_text = _("Ein Agent arbeitet gerade daran.")
        elif data.get("status") == "waiting_limit":
            job_text = _("Ein Agent-Job wartet auf freies Kontingent.")
        elif data.get("status") == "blocked":
            job_text = _("Ein Agent-Job wartet auf seinen Vorgänger im Epic.")
        else:
            job_text = _("Ein Agent-Job steht in der Warteschlange.")
        job_url = active.url
        for entry in active.links or []:
            if str(entry.get("label", "")).startswith("PR") and entry.get("url"):
                pr_url = entry["url"]
    history = []
    for entry in case.agira_history or []:
        moment = _when(entry.get("at")) if isinstance(entry, dict) else None
        if moment is not None:
            history.append(
                {
                    "status": entry.get("status", ""),
                    "label": STATUS_LABELS.get(entry.get("status"), entry.get("status")),
                    "at": moment,
                }
            )
    return {
        "item": item_id,
        "own": bool(case.agira_issue),
        "origin": case.get_agira_issue_origin_display() if case.agira_issue else "",
        "title": case.agira_title,
        "status": status,
        "label": STATUS_LABELS.get(status, status),
        "since": case.agira_status_since,
        "updated_at": case.agira_updated_at,
        "checked_at": case.agira_checked_at,
        "error": case.agira_error,
        "text": text,
        "waiting_on": waiting_on,
        "job_text": job_text,
        "job_url": job_url,
        "pr_url": pr_url,
        "url": _item_url(user, item_id),
        "history": list(reversed(history)),
        "answer_hint": case.is_open and status in DONE_STATUSES,
        "readable": read_tool_connection() is not None,
    }


def as_dict(case: SupportCase) -> dict | None:
    """The tracking state for the MCP server: plain values, nothing a model wrote."""
    state = progress(case)
    if state is None:
        return None
    return {
        "item": state["item"],
        "own_issue": state["own"],
        "title": state["title"] or None,
        "status": state["status"] or None,
        "status_since": state["since"].isoformat() if state["since"] else None,
        "stage": str(state["text"]),
        "waiting_on": state["waiting_on"],
        "queue": str(state["job_text"]) or None,
        "pr_url": state["pr_url"] or None,
        "checked_at": state["checked_at"].isoformat() if state["checked_at"] else None,
        "error": state["error"] or None,
        "history": [{"status": h["status"], "at": h["at"].isoformat()} for h in state["history"]],
    }
