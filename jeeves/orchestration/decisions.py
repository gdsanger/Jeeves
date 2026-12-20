"""Decisions by skill version (ADR 0116): what became of each proposal, counted by code.

One ``Decision`` row per proposal that has been decided, rebuilt from the proposal, its run and
the audit log; no model is called and the same data always gives the same rows. The memory's
experience summary (``jeeves.memory.condense_experience``) is untouched and keeps its own count.

Outcomes, exactly one per proposal (however many actions it holds):

- ``approved``: a person approved it and changed nothing before;
- ``edited``: a person approved it after changing arguments or files
  (``approvals.corrected``, ``approvals.files_attached``, ``approvals.file_detached``); the
  argument names are kept, never their values;
- ``rejected``: a person rejected a proposal that had actions;
- ``by_rule``: approved by rule (category A);
- ``expired``: nobody decided in time;
- ``dismissed``: an unclear proposal (no actions) a person closed, "Erledigt" or "Verwerfen";
- ``folded``: an unclear proposal merged into the one that carries its case.

Execution is a separate field: an approved proposal whose action failed stays approved.
Open proposals have no row. A run that is gone or never recorded a version leaves the version
empty (``link_known`` false): such rows are shown as "unbekannt", never guessed.

Human acceptance = unchanged / (unchanged + edited + rejected). Rule approvals, expiries,
dismissals and folds are not in the denominator: no person judged the proposal's content.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.models import SkillRun

from .models import Decision

EDIT_ACTIONS = ("approvals.corrected", "approvals.files_attached", "approvals.file_detached")
HUMAN = (Decision.Outcome.APPROVED, Decision.Outcome.EDITED, Decision.Outcome.REJECTED)
DECIDED = (
    Proposal.Status.APPROVED,
    Proposal.Status.EXECUTED,
    Proposal.Status.FAILED,
    Proposal.Status.REJECTED,
    Proposal.Status.EXPIRED,
    Proposal.Status.DISMISSED,
    Proposal.Status.FOLDED,
)
# How far back the hourly job rebuilds; older rows stay as they were last built.
REBUILD_DAYS = 120


def _outcome(proposal: Proposal, edited: bool) -> str:
    status = proposal.status
    if status == Proposal.Status.FOLDED:
        return Decision.Outcome.FOLDED
    if status == Proposal.Status.EXPIRED:
        return Decision.Outcome.EXPIRED
    if status in (Proposal.Status.DISMISSED, Proposal.Status.REJECTED):
        # An unclear proposal has no actions: closing it is not a verdict on a proposal.
        if not proposal.actions or status == Proposal.Status.DISMISSED:
            return Decision.Outcome.DISMISSED
        return Decision.Outcome.REJECTED
    if not proposal.decided_by_id:
        return Decision.Outcome.BY_RULE
    return Decision.Outcome.EDITED if edited else Decision.Outcome.APPROVED


def _execution(proposal: Proposal) -> str:
    if proposal.status == Proposal.Status.EXECUTED:
        return Decision.Execution.OK
    if proposal.status == Proposal.Status.FAILED:
        return Decision.Execution.FAILED
    return Decision.Execution.NONE


def _runs(run_urns) -> dict[str, tuple[str, str]]:
    """``run_urn`` -> (version, task_urn) for the runs that still exist."""
    ids: dict[str, list[int]] = {"run": [], "agentrun": []}
    for value in run_urns:
        try:
            urn = URN.parse(value)
        except InvalidURN:
            continue
        if urn.system == "jeeves" and urn.type in ids and urn.id.isdigit():
            ids[urn.type].append(int(urn.id))
    found: dict[str, tuple[str, str]] = {}
    for run in SkillRun.objects.filter(pk__in=ids["run"]).only("skill_version", "task_urn"):
        found[str(run.urn)] = (run.skill_version, run.task_urn)
    for run in AgentRun.objects.filter(pk__in=ids["agentrun"]).only("agent_version", "task_urn"):
        found[str(run.urn)] = (run.agent_version, run.task_urn)
    return found


def _edits(proposal_urns) -> dict[str, list[str]]:
    edits: dict[str, set[str]] = {}
    entries = AuditEntry.objects.filter(action__in=EDIT_ACTIONS, object_urn__in=proposal_urns)
    for entry in entries.only("action", "object_urn", "details").order_by("pk"):
        names = edits.setdefault(entry.object_urn, set())
        if entry.action == "approvals.corrected":
            names.update(str(n) for n in (entry.details or {}).get("arguments", []))
        else:
            names.add("attachments")
    return {urn: sorted(names) for urn, names in edits.items()}


def _decided_at(proposal: Proposal):
    if proposal.decided_at:
        return proposal.decided_at
    if proposal.status == Proposal.Status.EXPIRED:
        return proposal.expires_at
    return None


def rebuild(start, end) -> int:
    """Rebuild the rows of every proposal created in ``[start, end)``. Idempotent: running it
    twice for the same period gives the same rows. Returns the number of decided proposals."""
    proposals = list(Proposal.objects.filter(created_at__gte=start, created_at__lt=end))
    runs = _runs({p.run_urn for p in proposals})
    edits = _edits([str(p.urn) for p in proposals])
    decided = [p for p in proposals if p.status in DECIDED]
    with transaction.atomic():
        Decision.objects.filter(
            proposal__in=[p for p in proposals if p.status not in DECIDED]
        ).delete()
        for proposal in decided:
            version, task_urn = runs.get(proposal.run_urn, ("", ""))
            edited = edits.get(str(proposal.urn), [])
            Decision.objects.update_or_create(
                proposal=proposal,
                defaults={
                    "on_behalf_of_id": proposal.on_behalf_of_id,
                    "skill": proposal.skill,
                    "version": version,
                    "run_urn": proposal.run_urn,
                    "task_urn": task_urn,
                    "link_known": bool(version),
                    "category": proposal.category,
                    "outcome": _outcome(proposal, bool(edited)),
                    "execution": _execution(proposal),
                    "edited_fields": edited,
                    "proposed_at": proposal.created_at,
                    "decided_at": _decided_at(proposal),
                },
            )
    return len(decided)


def rebuild_recent(now=None) -> int:
    now = now or timezone.now()
    days = getattr(settings, "JEEVES_DECISIONS_REBUILD_DAYS", REBUILD_DAYS)
    return rebuild(now - timedelta(days=days), now + timedelta(seconds=1))


def totals(decisions) -> dict:
    """Counts for a set of decisions, plus the human acceptance (``None`` without a
    denominator: "Keine Daten")."""
    counts = Counter()
    for outcome, execution, link_known in decisions.values_list(
        "outcome", "execution", "link_known"
    ):
        counts[outcome] += 1
        if execution:
            counts[f"execution_{execution}"] += 1
        if not link_known:
            counts["unknown_version"] += 1
    result = {key: counts.get(key, 0) for key in Decision.Outcome.values}
    result.update(
        total=sum(counts[k] for k in Decision.Outcome.values),
        executed=counts["execution_ok"],
        execution_failed=counts["execution_failed"],
        unknown_version=counts["unknown_version"],
    )
    judged = sum(result[k] for k in HUMAN)
    result["human"] = judged
    result["acceptance"] = result["approved"] / judged if judged else None
    result["edit_rate"] = result["edited"] / judged if judged else None
    return result
