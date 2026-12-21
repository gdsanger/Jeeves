"""Collect and combine confirmed capability observations (ADR 0130)."""

import unicodedata

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Max

from jeeves.audit import service as audit
from jeeves.core.urn import URN, InvalidURN

from . import capability_checks
from .models import CapabilityGap, CapabilityObservation, Task

TITLE_LIMIT = 160


class ObservationError(ValueError):
    """A requested observation or group could not be used."""


def groups(user):
    return CapabilityGap.objects.filter(on_behalf_of=user, merged_into__isnull=True)


def overview(user):
    return (
        groups(user)
        .annotate(
            source_count=Count("observations__task__origin_urn", distinct=True),
            last_observed_at=Max("observations__created_at"),
        )
        .order_by("-last_observed_at", "title", "pk")
    )


def _title(value):
    title = " ".join(value.split())
    key = " ".join(unicodedata.normalize("NFKC", title).casefold().split())
    if not title or len(title) > TITLE_LIMIT or len(key) > 480 or "\0" in title:
        raise ObservationError("invalid_title")
    return title, key


def lock_owner(user):
    # Serialize confirmation and grouping for this owner. There is no network I/O in this lock.
    get_user_model().objects.select_for_update().get(pk=user.pk)


def _group(user, pk):
    group = CapabilityGap.objects.filter(on_behalf_of=user, pk=pk).first()
    if group is None:
        raise ObservationError("unknown_group")
    return group.merged_into or group


MATCHES = ("available", "setup")
# What a person may collect as a gap against the check's suggestion (ADR 0137).
OVERRIDABLE = (*MATCHES, "unclear")


def source_urn(task):
    try:
        urn = URN.parse(task.origin_urn)
        if urn.system == "jeeves" and urn.type in capability_checks.SOURCES and urn.id.isdecimal():
            return urn
    except InvalidURN:
        pass
    return None


def recorded(task, user):
    if task is None:
        return None
    return (
        CapabilityObservation.objects.filter(
            task=task, task__on_behalf_of=user, gap__on_behalf_of=user
        )
        .select_related("gap")
        .first()
    )


@transaction.atomic
def confirm(task_id, *, user, title="", group_id=None, override=False):
    """Keep one observation per confirmed check, even on repeated submissions.

    A check that found a matching capability, or none, is collected only if the person says it
    is a gap anyway (``override``, ADR 0137): the model suggests, the person decides. An unclear
    check needs the person's own note as its excerpt.
    """
    lock_owner(user)
    task = Task.objects.filter(
        pk=task_id,
        on_behalf_of=user,
        status=Task.Status.DONE,
        kind=Task.Kind.CAPABILITY,
        name=capability_checks.NAME,
    ).first()
    if (
        task is None
        or not isinstance(task.result, dict)
        or task.result.get("status") not in (("gap", *OVERRIDABLE) if override else ("gap",))
        or not task.result.get("evidence")
    ):
        raise ObservationError("not_a_gap")
    existing = recorded(task, user)
    if existing is not None:
        return existing
    urn = source_urn(task)
    if urn is None or capability_checks.source_for(urn.type, int(urn.id), user) is None:
        raise ObservationError("missing_source")

    if group_id is not None:
        gap = _group(user, group_id)
    else:
        title, key = _title(title)
        row, _created = CapabilityGap.objects.get_or_create(
            on_behalf_of=user, normalized_title=key, defaults={"title": title}
        )
        gap = row.merged_into or row
    observation = CapabilityObservation.objects.create(gap=gap, task=task)
    audit.record(
        action="orchestration.capability_observed",
        on_behalf_of=user,
        actor_user=user,
        object_urn=task.urn,
        details={
            "group": gap.pk,
            "observation": observation.pk,
            "override": task.result["status"] != "gap",
        },
    )
    return observation


@transaction.atomic
def merge(source_id, target_id, *, user):
    """Move observations and keep old group URLs and titles as aliases."""
    lock_owner(user)
    source = CapabilityGap.objects.filter(on_behalf_of=user, pk=source_id).first()
    if source is None:
        raise ObservationError("unknown_group")
    target = _group(user, target_id)
    if source.merged_into_id:
        return source.merged_into
    if source.pk == target.pk:
        return target
    source.observations.update(gap=target)
    source.aliases.update(merged_into=target)
    source.merged_into = target
    source.save(update_fields=["merged_into"])
    audit.record(
        action="orchestration.capability_groups_merged",
        on_behalf_of=user,
        actor_user=user,
        details={"from_group": source.pk, "into_group": target.pk},
    )
    return target


def evidence(group, user, *, offset=0, limit=30, ids=None):
    """Return one page or selected confirmed checks and resolve their source links in batches."""
    query = group.observations.filter(
        task__on_behalf_of=user, gap__on_behalf_of=user
    ).select_related("task")
    if ids is not None:
        query = query.filter(pk__in=ids)
    observations = list(query[offset : offset + limit])
    rows = [(observation, source_urn(observation.task)) for observation in observations]
    sources = {}
    for kind, model in capability_checks.SOURCES.items():
        ids = {int(urn.id) for _, urn in rows if urn is not None and urn.type == kind}
        if ids:
            owned = model.objects.filter(pk__in=ids, on_behalf_of=user).in_bulk()
            sources.update({(kind, pk): source for pk, source in owned.items()})
    return [
        {
            "observation": observation,
            "source": sources.get((urn.type, int(urn.id))) if urn else None,
            "kind": urn.type if urn else "",
        }
        for observation, urn in rows
    ]
