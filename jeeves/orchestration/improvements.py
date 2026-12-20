"""Prepare and review improvements suggested by confirmed capability gaps (ADR 0132)."""

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jeeves.audit import service as audit

from . import capability_assessments as assessments
from . import capability_observations as observations
from . import improvement_issues
from .models import CapabilityGap, ImprovementProposal, Task

Status = ImprovementProposal.Status
ACTIONS = {
    "save": None,
    "discuss": Status.DISCUSS,
    "defer": Status.DEFERRED,
    "decline": Status.DECLINED,
    "approve": Status.APPROVED,
}
TITLE_LIMIT = 160
BRIEF_LIMIT = 3000


class ReviewError(ValueError):
    """A proposal cannot be prepared or changed in its current state."""


def list_for(user):
    return ImprovementProposal.objects.filter(on_behalf_of=user, gap__on_behalf_of=user)


def _for_group(group, user):
    return list_for(user).filter(Q(gap=group) | Q(gap__merged_into=group))


def _basis(group, user):
    task = assessments.latest(group, user, completed=True)
    return task if task and task.result.get("status") == "assessed" else None


@transaction.atomic
def prepare(gap_id, *, user):
    """Open one draft for a gap or reuse an existing proposal after a merge."""
    observations.lock_owner(user)
    gap = CapabilityGap.objects.filter(pk=gap_id, on_behalf_of=user).first()
    if gap is None:
        raise ReviewError("unknown")
    gap = gap.merged_into or gap
    existing = _for_group(gap, user).order_by("pk").first()
    if existing is not None:
        return existing
    if not gap.observations.filter(task__on_behalf_of=user).exists():
        raise ReviewError("no_evidence")
    proposal = ImprovementProposal.objects.create(
        gap=gap, title=gap.title, on_behalf_of=user, assessment=_basis(gap, user)
    )
    _audit(proposal, user, "prepared")
    return proposal


def preferred(group, user):
    return _for_group(group, user).order_by("pk").first()


def _audit(proposal, user, action, previous=""):
    audit.record(
        action=f"orchestration.improvement_{action}",
        on_behalf_of=user,
        actor_user=user,
        object_urn=proposal.urn,
        details={
            "gap": proposal.gap_id,
            "status": proposal.status,
            "previous_status": previous,
            "revision": proposal.revision,
        },
    )


@transaction.atomic
def review(pk, *, user, expected_revision, action, title="", brief=""):
    """Save a brief and its decision together. A stale form cannot replace a later decision."""
    proposal = list_for(user).select_for_update().filter(pk=pk).first()
    if proposal is None:
        raise ReviewError("unknown")
    if proposal.revision != expected_revision:
        raise ReviewError("stale")
    previous = proposal.status
    if action == "reopen" and previous not in ImprovementProposal.REVIEWABLE:
        if improvement_issues.state(proposal)["status"] in improvement_issues.BLOCKING:
            raise ReviewError("issue_active")
        proposal.status = Status.DRAFT
        proposal.decided_at = None
    elif action in ACTIONS and previous in ImprovementProposal.REVIEWABLE:
        title, brief = title.strip(), brief.strip()
        if not title or len(title) > TITLE_LIMIT or len(brief) > BRIEF_LIMIT:
            raise ReviewError("invalid")
        if action == "approve" and not brief:
            raise ReviewError("missing_brief")
        proposal.title, proposal.brief = title, brief
        proposal.status = ACTIONS[action] or previous
        if proposal.status not in ImprovementProposal.REVIEWABLE:
            proposal.decided_at = timezone.now()
    else:
        raise ReviewError("state")
    proposal.revision += 1
    proposal.save(
        update_fields=["title", "brief", "status", "revision", "decided_at", "updated_at"]
    )
    _audit(proposal, user, action, previous)
    return proposal


def evidence_basis(proposal):
    # A proposal may have been loaded before its evidence group was merged.
    original = CapabilityGap.objects.select_related("merged_into").get(
        pk=proposal.gap_id, on_behalf_of_id=proposal.on_behalf_of_id
    )
    gap = original.merged_into or original
    assessment = proposal.assessment
    assessment_result = (
        assessment.result
        if assessment
        and assessment.on_behalf_of_id == proposal.on_behalf_of_id
        and assessment.status == Task.Status.DONE
        else {}
    )
    return {
        "gap": gap,
        "frequency": assessments.frequency(gap),
        "assessment": assessment_result,
        "assessment_stale": bool(assessment_result)
        and (gap.pk != proposal.gap_id or assessments.is_stale(gap, assessment_result)),
    }
