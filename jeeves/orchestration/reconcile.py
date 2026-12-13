"""Reconcilers: code-only follow-ups that keep a business application in step (ADR 0038).

The first one records merges in Agira's Agent Queue whose GitHub webhook never arrived:

1. ``check_agent_queue_merges`` (classified *read*) tells which PRs of "Merge fehlt" jobs
   GitHub reports as merged. Agira asks GitHub; Jeeves has no GitHub connection.
2. For each such job, once (an event per job makes it idempotent), Jeeves creates a proposal
   with one declared action, ``record_agent_queue_merge(job_id)`` (classified *write*). The job
   id comes from Agira's own answer, never from a model. Rules decide the category (default A);
   category A is approved by rule unless the emergency stop is on, anything else waits for the
   person. Agira asks GitHub again before it records anything.

No model call. A failed action is not retried (it needs a new proposal); the "Merge fehlt"
notice stays, so the person still sees the case. Jeeves never merges a PR.
"""

from __future__ import annotations

import logging

from jeeves.approvals import service as approvals
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.core.principal import principal
from jeeves.rules.engine import Facts, decide

from . import service
from .notices import entries

logger = logging.getLogger(__name__)

SKILL = "agira-record-merge"
CONNECTION = "agira"
CHECK_TOOL = "check_agent_queue_merges"
ACTION_TOOL = "record_agent_queue_merge"
EVENT_SOURCE = "agira-queue"
EVENT_TYPE = "agira.pr_merged"


def _connection() -> Connection | None:
    """The connection, only if the check is read and the action write (a person decided)."""
    connection = Connection.objects.filter(slug=CONNECTION, enabled=True).first()
    if connection is None:
        return None
    tools = {t.name: t for t in Tool.objects.filter(connection=connection)}
    check, action = tools.get(CHECK_TOOL), tools.get(ACTION_TOOL)
    if not (check and check.is_callable and check.classification == Tool.Classification.READ):
        return None
    if not (action and action.is_callable and action.classification == Tool.Classification.WRITE):
        return None
    return connection


def _merged_jobs(raw: list) -> list[dict]:
    jobs = []
    for entry in raw:
        if not isinstance(entry, dict) or entry.get("github_state") != "merged":
            continue
        job_id, pr = entry.get("job_id"), entry.get("pr_number")
        if isinstance(job_id, int) and not isinstance(job_id, bool) and job_id > 0:
            jobs.append({"job_id": job_id, "pr_number": pr if isinstance(pr, int) else None})
    return jobs


def _propose(job: dict, event, *, on_behalf_of):
    job_id, pr = job["job_id"], job["pr_number"]
    facts = Facts(skill=SKILL, status="ok", inputs=dict(job), result=None, confidence=None)
    decision = decide(facts, default_category="A")
    action = {
        "name": "record_merge",
        "connection": CONNECTION,
        "tool": ACTION_TOOL,
        "arguments": {"job_id": job_id},
        "target_args": ["job_id"],
    }
    pr_text = f"PR #{pr}" if pr else "PR"
    proposal = approvals.create(
        skill=SKILL,
        run_urn=str(event.urn),
        category=decision.category,
        title=f"Merge von {pr_text} in Agira nachtragen (Job #{job_id})",
        actions=[action],
        on_behalf_of=on_behalf_of,
        summary=(
            f"GitHub meldet {pr_text} als gemergt, in der Agent Queue steht Job #{job_id} "
            "noch auf „Merge fehlt“. Agira prüft vor dem Eintragen selbst bei GitHub nach."
        ),
        contexts=decision.contexts,
    )
    if decision.category == "A" and not service.is_paused():
        proposal = approvals.approve_by_rule(proposal)
    return proposal


def reconcile_agira_merges(*, on_behalf_of=None) -> list:
    """Create (and, in category A, execute) one proposal per newly merged job."""
    connection = _connection()
    if connection is None:
        return []
    user = on_behalf_of or principal()
    try:
        result = call_tool(connection, CHECK_TOOL, {}, on_behalf_of=user)
    except (McpError, ToolRefused) as exc:
        logger.warning("Agira merge check failed: %s", type(exc).__name__)
        return []
    if result.is_error:
        return []
    proposals = []
    for job in _merged_jobs(entries(result)):
        event, created = service.accept_event(
            source=EVENT_SOURCE,
            external_id=f"merged:{job['job_id']}",
            type=EVENT_TYPE,
            on_behalf_of=user,
            payload=job,
        )
        if created:
            proposals.append(_propose(job, event, on_behalf_of=user))
    return proposals
