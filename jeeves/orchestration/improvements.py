"""Prepare and review improvements suggested by confirmed capability gaps (ADR 0132)."""

import re

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from jeeves.audit import service as audit

from . import capability_assessments as assessments
from . import capability_observations as observations
from . import improvement_issues
from .models import CapabilityGap, ImprovementProposal, ImprovementVerificationPlan, Task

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
        proposal.roadmap_id = ""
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
        update_fields=[
            "title",
            "brief",
            "status",
            "revision",
            "decided_at",
            "roadmap_id",
            "updated_at",
        ]
    )
    _audit(proposal, user, action, previous)
    return proposal


ROADMAP_ID = re.compile(r"J[0-9]{2}")


@transaction.atomic
def map_roadmap(pk, *, user, expected_revision, roadmap_id):
    """Assign or clear (blank) the owner's roadmap ID of an approved improvement (ADR 0138).

    Only the format is checked here; whether the ID occurs in the repository roadmap is judged
    at reconciliation, so mapping works while GitHub is unavailable. A change advances the
    revision; the audit entry holds IDs and the revision, never text.
    """
    value = str(roadmap_id or "").strip()
    if value and not ROADMAP_ID.fullmatch(value):
        raise ReviewError("invalid")
    proposal = list_for(user).select_for_update(of=("self",)).filter(pk=pk).first()
    if proposal is None:
        raise ReviewError("unknown")
    if proposal.revision != expected_revision:
        raise ReviewError("stale")
    if proposal.status != Status.APPROVED:
        raise ReviewError("state")
    previous = proposal.roadmap_id
    if value == previous:
        return proposal
    if (
        value
        and ImprovementProposal.objects.filter(on_behalf_of=user, roadmap_id=value)
        .exclude(pk=proposal.pk)
        .exists()
    ):
        raise ReviewError("duplicate")
    proposal.roadmap_id = value
    proposal.revision += 1
    try:
        with transaction.atomic():
            proposal.save(update_fields=["roadmap_id", "revision", "updated_at"])
    except IntegrityError as exc:
        raise ReviewError("duplicate") from exc
    audit.record(
        action="orchestration.improvement_roadmap_mapped",
        on_behalf_of=user,
        actor_user=user,
        object_urn=proposal.urn,
        details={"previous_id": previous, "roadmap_id": value, "revision": proposal.revision},
    )
    return proposal


PLAN_FIELDS = {
    "expected_outcome": 2000,
    "verification_check": 2000,
    "baseline": 2000,
    "observation_window": 200,
}


@transaction.atomic
def save_verification_plan(pk, *, user, expected_revision, **values):
    """Create or update the plan of one owned improvement.

    The proposal row is locked because a first plan has no row to lock. Revision 0 is the empty
    form. Plan text stays local: the audit entry holds only the URN and the plan revision.
    """
    proposal = list_for(user).select_for_update(of=("self",)).filter(pk=pk).first()
    if proposal is None:
        raise ReviewError("unknown")
    plan = ImprovementVerificationPlan.objects.filter(improvement=proposal).first()
    if (plan.revision if plan else 0) != expected_revision:
        raise ReviewError("stale")
    cleaned = {name: str(values.get(name, "")).strip() for name in PLAN_FIELDS}
    if any(not cleaned[name] or len(cleaned[name]) > limit for name, limit in PLAN_FIELDS.items()):
        raise ReviewError("invalid")
    if plan is None:
        plan = ImprovementVerificationPlan.objects.create(
            improvement=proposal, revision=1, **cleaned
        )
    else:
        for name, value in cleaned.items():
            setattr(plan, name, value)
        plan.revision += 1
        plan.save(update_fields=[*cleaned, "revision", "updated_at"])
    audit.record(
        action="orchestration.improvement_plan_saved",
        on_behalf_of=user,
        actor_user=user,
        object_urn=proposal.urn,
        details={"plan_revision": plan.revision},
    )
    return plan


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
