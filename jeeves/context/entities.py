"""Reading people, organizations and projects (ADR 0125).

An entity merged into another stands for that one: ``root`` follows ``merged_into`` to the
entity that is shown, ``group`` is the root with every entity merged into it. Identifiers and
relations stay on the entity that brought them, so a merge is undone by clearing one pointer;
everything here reads them over the whole group. Writes go only through
``jeeves.orchestration.entities``.
"""

from __future__ import annotations

from django.db.models import Q

from jeeves.core.urn import URN, InvalidURN

from .models import Entity, EntityIdentifier, EntityRelation

MAX_DEPTH = 20  # merge chains are short; this only guards against a cycle made by hand


def urn_of(entity: Entity) -> str:
    return str(entity.urn)


def parse(urn: str) -> int | None:
    """The pk of a ``jeeves:entity:<pk>`` URN, else ``None``."""
    try:
        parsed = URN.parse(urn)
    except InvalidURN:
        return None
    if parsed.system != "jeeves" or parsed.type != "entity" or not parsed.id.isdigit():
        return None
    return int(parsed.id)


def root(entity: Entity) -> Entity:
    """The entity shown for ``entity``: itself, or the one it was (in turn) merged into."""
    seen = {entity.pk}
    while entity.merged_into_id is not None and len(seen) < MAX_DEPTH:
        entity = Entity.objects.get(pk=entity.merged_into_id)
        if entity.pk in seen:
            break
        seen.add(entity.pk)
    return entity


def group_ids(entity: Entity) -> list[int]:
    """``entity`` and every entity merged into it, directly or through another merge."""
    ids, frontier = [entity.pk], [entity.pk]
    while frontier and len(ids) < 500:
        frontier = [
            pk
            for pk in Entity.objects.filter(merged_into_id__in=frontier).values_list(
                "pk", flat=True
            )
            if pk not in ids
        ]
        ids.extend(frontier)
    return ids


def holders(user, scheme: str, value: str, *, kind: str = "") -> list[Entity]:
    """Every shown entity that holds this identifier (a mail address may be shared),
    optionally only of one kind, oldest first."""
    rows = EntityIdentifier.objects.filter(
        on_behalf_of=user, scheme=scheme, value=value
    ).select_related("entity")
    shown: dict[int, Entity] = {}
    for row in rows.order_by("entity_id"):
        entity = root(row.entity)
        if not kind or entity.kind == kind:
            shown.setdefault(entity.pk, entity)
    return list(shown.values())


def resolve_urn(urn: str, user) -> Entity | None:
    """The shown entity for a ``jeeves:entity`` URN of ``user``."""
    pk = parse(urn)
    if pk is None:
        return None
    entity = Entity.objects.filter(pk=pk, on_behalf_of=user).first()
    return root(entity) if entity else None


def labels(entity: Entity) -> list[str]:
    """The context labels of the entity and of every entity merged into it."""
    found: set[str] = set()
    for values in Entity.objects.filter(pk__in=group_ids(entity)).values_list(
        "contexts", flat=True
    ):
        found.update(v for v in values or [] if isinstance(v, str))
    return sorted(found)


def identifiers(entity: Entity):
    return EntityIdentifier.objects.filter(entity_id__in=group_ids(entity))


def emails(entity: Entity) -> list[str]:
    return sorted(set(identifiers(entity).filter(scheme="email").values_list("value", flat=True)))


def external_ids(entity: Entity, scheme: str) -> list[str]:
    return sorted(set(identifiers(entity).filter(scheme=scheme).values_list("value", flat=True)))


def find(user, scheme: str, value: str) -> Entity | None:
    """The shown entity that holds this identifier, or ``None``."""
    row = (
        EntityIdentifier.objects.filter(on_behalf_of=user, scheme=scheme, value=value)
        .select_related("entity")
        .first()
    )
    return root(row.entity) if row else None


def relations(entity: Entity, *, states=None):
    """Relations from the entity's group, and relations of other entities that point at it."""
    ids = group_ids(entity)
    urns = [f"jeeves:entity:{pk}" for pk in ids]
    qs = EntityRelation.objects.filter(Q(entity_id__in=ids) | Q(target_urn__in=urns))
    if states is not None:
        qs = qs.filter(state__in=states)
    return qs.select_related("entity")


def target(relation: EntityRelation) -> Entity | None:
    """The shown entity a relation points at, if it points at one."""
    pk = parse(relation.target_urn)
    entity = Entity.objects.filter(pk=pk).first() if pk else None
    return root(entity) if entity else None
