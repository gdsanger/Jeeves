"""The only way to write audit entries."""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from jeeves.core.urn import URN

from .models import AuditEntry


def record(
    *,
    action: str,
    on_behalf_of,
    outcome: str = AuditEntry.Outcome.OK,
    actor_user=None,
    object_urn: URN | str | None = None,
    skill: str = "",
    contexts: Iterable[str] = (),
    cost_eur: Decimal | None = None,
    approval_urn: URN | str | None = None,
    details: dict | None = None,
) -> AuditEntry:
    """Append one audit entry.

    ``actor_user`` set means a person acted; ``None`` means Jeeves acted on
    behalf of ``on_behalf_of`` (single user today, ADR 0003). ``details`` must
    hold metadata only, never content such as mail bodies or prompts.
    URNs are validated before anything is written.
    """
    if object_urn is not None and not isinstance(object_urn, URN):
        object_urn = URN.parse(object_urn)
    if approval_urn is not None and not isinstance(approval_urn, URN):
        approval_urn = URN.parse(approval_urn)
    return AuditEntry.objects.create(
        actor_type=AuditEntry.ActorType.USER if actor_user else AuditEntry.ActorType.JEEVES,
        actor_user=actor_user,
        on_behalf_of=on_behalf_of,
        action=action,
        object_urn=str(object_urn) if object_urn else "",
        skill=skill,
        contexts=list(contexts),
        outcome=outcome,
        cost_eur=cost_eur,
        approval_urn=str(approval_urn) if approval_urn else "",
        details=details or {},
    )
