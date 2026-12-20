"""People, organizations and projects, and how they connect (ADR 0125).

The only place that writes ``Entity``, ``EntityIdentifier`` and ``EntityRelation``:

- **Context labels.** An entity carries one or more context labels, like matters and sources.
  An import adds its label to an entity it finds again; the person sets the labels by hand.
  Relations and merges are allowed across labels (a project ordered through one company for
  the end customer of another belongs to both). The customer view reads mail only from
  mailboxes that share a label with the entity.
- **Stable ids before names.** An import looks an entity up by the business application's id
  (``kigis:partner``, ``kigis:kontakt``, ``kigis:projekt``), then by mail address; a match by
  name alone never reuses an entity. It creates a new one and a ``same_as`` suggestion that a
  person merges or dismisses. Two people with the same name stay two.
- **Imports propose.** What an import creates is a candidate ("Zu prüfen"); its relations are
  candidates the person confirms or dismisses. Identifiers and relations are unique, so a
  repeated import adds nothing twice and never brings a dismissed relation back.
- **Merging is reversible.** A merge sets ``merged_into`` and moves nothing; undoing it clears
  the pointer, and both entities have their own identifiers and relations again. Splitting
  moves the identifiers and relations the person picks to a new entity.
- **Reading business applications** only through *read* tools (``partner_abrufen``, Agira's
  ``list_projects``) on a person's click; nothing is written to KiGis or Agira.

The customer view (``overview``) is built by code from local rows and stored snapshots (board
notices); a page view calls no business application. Each fact carries where it comes from.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, MailMessage, SentMail, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.context import entities as read
from jeeves.context.models import Entity, EntityIdentifier, EntityRelation, Matter
from jeeves.skills.sources import agira_project_list

from .dashboard import _rows, invoice_totals
from .models import Commitment, Notice, SupportCase

logger = logging.getLogger(__name__)

KIGIS_CONNECTION = "kigis"
KIGIS_PARTNER_TOOL = "partner_abrufen"
KIGIS_SEARCH_TOOL = "partner_suchen"
KIGIS_SEARCH_LIMIT = 10
UUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
NAME_MAX = 200
SHOWN = 10
MAIL_DAYS = 180
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
EMAIL = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")
CONTEXT_MAX = 40

# Which relation may join which kinds: (from, to).
RELATION_KINDS = {
    EntityRelation.Relation.WORKS_AT: (Entity.Kind.PERSON, Entity.Kind.ORGANIZATION),
    EntityRelation.Relation.MEMBER_OF: (Entity.Kind.PERSON, Entity.Kind.PROJECT),
    EntityRelation.Relation.PROJECT_OF: (Entity.Kind.PROJECT, Entity.Kind.ORGANIZATION),
}


class EntityError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class ImportResult:
    entity: Entity | None = None
    created: int = 0
    reused: int = 0
    relations: int = 0
    suggestions: int = 0
    names: list[str] = field(default_factory=list)


def _record(action: str, entity: Entity, *, by_user=None, details: dict | None = None) -> None:
    audit.record(
        action=f"orchestration.{action}",
        on_behalf_of=entity.on_behalf_of,
        actor_user=by_user,
        object_urn=entity.urn,
        contexts=list(entity.contexts or []),
        details=details or {},
    )


def clean_contexts(values) -> list[str]:
    """Labels from a list or a comma-separated text; at least one."""
    if isinstance(values, str):
        values = values.split(",")
    labels = []
    for value in values or []:
        label = " ".join(str(value or "").split()).lower()[:CONTEXT_MAX]
        if label and label not in labels:
            labels.append(label)
    if not labels:
        raise EntityError("An entity needs a context.", reason="context")
    return labels[:10]


def clean_context(value: str) -> str:
    label = " ".join(str(value or "").split()).lower()[:CONTEXT_MAX]
    if not label:
        raise EntityError("An entity needs a context.", reason="context")
    return label


def _name(value: str) -> str:
    name = " ".join(str(value or "").split())[:NAME_MAX]
    if not name:
        raise EntityError("An entity needs a name.", reason="name")
    return name


def _email(value) -> str:
    address = str(value or "").strip().lower()
    return address if EMAIL.match(address) and len(address) <= 320 else ""


def get(pk: int, user) -> Entity | None:
    return Entity.objects.filter(pk=pk, on_behalf_of=user).first()


def known_contexts(user) -> list[str]:
    """Context labels to pick from: those already used by entities, matters and mailboxes."""
    from jeeves.connections.models import Mailbox

    labels: set[str] = set()
    for values in Entity.objects.filter(on_behalf_of=user).values_list("contexts", flat=True):
        labels.update(v for v in values or [] if isinstance(v, str))
    for values in Matter.objects.filter(on_behalf_of=user).values_list("contexts", flat=True):
        labels.update(v for v in values or [] if isinstance(v, str))
    for values in Mailbox.objects.values_list("contexts", flat=True):
        labels.update(v for v in values or [] if isinstance(v, str))
    return sorted(label for label in labels if label)


def listing(user, *, context: str = "", kind: str = "", query: str = ""):
    """Shown entities (not merged away), optionally with one context label (theirs or of an
    entity merged into them), of one kind or with a name part."""
    qs = Entity.objects.filter(on_behalf_of=user, merged_into__isnull=True)
    if context:
        qs = qs.filter(Q(contexts__contains=[context]) | Q(merged__contexts__contains=[context]))
    if kind:
        qs = qs.filter(kind=kind)
    if query:
        qs = qs.filter(Q(name__icontains=query) | Q(identifiers__value__icontains=query))
    return qs.distinct().order_by("name", "pk")


# --- identifiers -------------------------------------------------------------------------


def _add_identifier(entity: Entity, scheme: str, value: str, source_urn: str = "") -> bool:
    """Add an identifier unless an entity already has it (a mail address: unless this entity
    already has it; others may share it). ``True`` if added."""
    rows = EntityIdentifier.objects.filter(
        on_behalf_of=entity.on_behalf_of, scheme=scheme, value=value
    )
    if scheme == "email":
        rows = rows.filter(entity_id__in=read.group_ids(entity))
    exists = rows.exists()
    if exists:
        return False
    try:
        with transaction.atomic():
            EntityIdentifier.objects.create(
                entity=entity,
                on_behalf_of=entity.on_behalf_of,
                scheme=scheme,
                value=value,
                source_urn=source_urn,
            )
    except IntegrityError:
        return False
    return True


def add_email(entity: Entity, value: str, *, by_user) -> Entity:
    """The person adds a mail address. A person's address is refused if another person of the
    context holds it (it is how an import finds the person); organizations and projects may
    share an address."""
    address = _email(value)
    if not address:
        raise EntityError("Not a mail address.", reason="email")
    if _person_address_taken(entity.on_behalf_of, entity.kind, address, entity):
        raise EntityError("Another person has this address.", reason="identifier_taken")
    if _add_identifier(entity, "email", address):
        _record("entity_identifier_added", entity, by_user=by_user, details={"scheme": "email"})
    return entity


# --- creating and matching ---------------------------------------------------------------


def create(*, by_user, kind: str, name: str, context: str, emails=(), notes: str = "") -> Entity:
    """The person creates an entity with one or more context labels (``context``: a list or a
    comma-separated text); it is confirmed. A person's mail address another person holds is
    refused (the person then opens that entity)."""
    if kind not in Entity.Kind.values:
        raise EntityError("Unknown kind.", reason="kind")
    labels, name = clean_contexts(context), _name(name)
    addresses = [a for a in (_email(v) for v in emails) if a]
    for address in addresses:
        if _person_address_taken(by_user, kind, address):
            raise EntityError("Another person has this address.", reason="identifier_taken")
    with transaction.atomic():
        entity = Entity.objects.create(
            kind=kind,
            name=name,
            contexts=labels,
            notes=(notes or "")[:5000],
            state=Entity.State.CONFIRMED,
            on_behalf_of=by_user,
        )
        for address in addresses:
            _add_identifier(entity, "email", address)
        _suggest_same_name(entity)
        _record("entity_created", entity, by_user=by_user, details={"kind": kind})
    return entity


def _same_name(entity: Entity):
    return (
        Entity.objects.filter(
            on_behalf_of=entity.on_behalf_of,
            kind=entity.kind,
            merged_into__isnull=True,
            name__iexact=entity.name,
        )
        .exclude(pk=entity.pk)
        .order_by("pk")
    )


def _suggest_same_name(entity: Entity) -> int:
    """A ``same_as`` suggestion to each older entity of the same name, kind and context. Never
    a merge: the person decides. A pair the person kept apart is not suggested again."""
    count = 0
    for other in _same_name(entity):
        pair = Q(entity=entity, target_urn=str(other.urn)) | Q(
            entity=other, target_urn=str(entity.urn)
        )
        if EntityRelation.objects.filter(pair, relation=EntityRelation.Relation.SAME_AS).exists():
            continue
        EntityRelation.objects.create(
            entity=entity,
            relation=EntityRelation.Relation.SAME_AS,
            target_urn=str(other.urn),
            state=EntityRelation.State.CANDIDATE,
            origin=EntityRelation.Origin.NAME,
        )
        count += 1
    return count


def _person_address_taken(user, kind, address, entity=None) -> bool:
    if kind != Entity.Kind.PERSON:
        return False
    own = read.root(entity).pk if entity is not None else None
    return any(p.pk != own for p in read.holders(user, "email", address, kind=Entity.Kind.PERSON))


def _obtain(
    user,
    *,
    kind: str,
    name: str,
    context: str,
    ids: list[tuple[str, str]],
    emails: list[str],
    source_urn: str,
    result: ImportResult,
) -> Entity:
    """The entity for an imported record: by stable id first; a person then by mail address,
    if exactly one person of the context holds it (one person may be a contact of several
    organizations, each with its own KiGis contact id); else a new candidate (and a ``same_as``
    suggestion if another entity has its name). Organizations and projects are never matched
    by mail address: several companies of one owner often share one."""
    entity = None
    for scheme, value in ids:
        entity = read.find(user, scheme, value)
        if entity is not None:
            break
    if entity is None and kind == Entity.Kind.PERSON:
        for address in emails:
            found = read.holders(user, "email", address, kind=kind)
            if len(found) == 1:
                entity = found[0]
                break
    if entity is not None:
        result.reused += 1
        if context not in (entity.contexts or []):
            entity.contexts = [*(entity.contexts or []), context]
            entity.save(update_fields=["contexts", "updated_at"])
    else:
        entity = Entity.objects.create(
            kind=kind,
            name=_name(name),
            contexts=[context],
            state=Entity.State.CANDIDATE,
            on_behalf_of=user,
        )
        result.created += 1
        result.names.append(entity.name)
        result.suggestions += _suggest_same_name(entity)
    for scheme, value in ids:
        _add_identifier(entity, scheme, value, source_urn)
    for address in emails:
        _add_identifier(entity, "email", address, source_urn)
    return entity


def _propose_relation(
    entity: Entity,
    relation: str,
    target: Entity,
    *,
    origin: str,
    source_urn: str = "",
    external_id: str = "",
) -> bool:
    """A candidate relation, once. ``True`` if a new row was written."""
    if entity.pk == target.pk:
        return False
    _, created = EntityRelation.objects.get_or_create(
        entity=entity,
        relation=relation,
        target_urn=str(target.urn),
        defaults={
            "state": EntityRelation.State.CANDIDATE,
            "origin": origin,
            "source_urn": source_urn,
            "external_id": external_id,
        },
    )
    return created


# --- KiGis and Agira -----------------------------------------------------------------------


def _answer(result: ToolResult) -> dict:
    if isinstance(result.structured, dict):
        inner = result.structured.get("result")
        return inner if isinstance(inner, dict) else result.structured
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _kigis_read(tool: str, arguments: dict, *, by_user) -> dict:
    connection = Connection.objects.filter(slug=KIGIS_CONNECTION, enabled=True).first()
    if connection is None:
        raise EntityError("KiGis is not connected.", reason="no_connection")
    spec = Tool.objects.filter(connection=connection, name=tool).first()
    if spec is None or not spec.is_callable or spec.classification != Tool.Classification.READ:
        raise EntityError(f"KiGis tool {tool} is not classified read.", reason="tool")
    try:
        result = call_tool(connection, tool, arguments, on_behalf_of=by_user)
    except (McpError, ToolRefused) as exc:
        logger.warning("KiGis %s failed: %s", tool, type(exc).__name__)
        raise EntityError("KiGis did not answer.", reason="kigis_failed") from None
    if result.is_error:
        raise EntityError("KiGis answered with an error.", reason="kigis_error")
    return _answer(result)


def _safe_id(value) -> str:
    text = str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
    return text if SAFE_ID.match(text) else ""


def _contact_name(contact: dict) -> str:
    parts = [contact.get("vorname"), contact.get("nachname")]
    return " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())


@dataclass(frozen=True)
class PartnerHit:
    id: str
    number: str = ""
    name: str = ""


def find_kigis_partners(reference: str, *, by_user) -> list[PartnerHit]:
    """What the person typed to name a KiGis partner: its id, its partner number or words of
    its name. An id is used as it is; anything else goes to KiGis' read tool
    ``partner_suchen``. A partner number that matches exactly is the one partner meant;
    otherwise every hit is returned (at most ``KIGIS_SEARCH_LIMIT``) for the person to pick.
    Nothing is imported here."""
    reference = " ".join((reference or "").split())[:100]
    if not reference:
        raise EntityError("No KiGis partner named.", reason="partner_id")
    if UUID.match(reference):
        return [PartnerHit(id=reference.lower())]
    try:
        answer = _kigis_read(
            KIGIS_SEARCH_TOOL,
            {"text": reference, "limit": KIGIS_SEARCH_LIMIT},
            by_user=by_user,
        )
    except EntityError as exc:
        if exc.reason == "tool":
            raise EntityError(str(exc), reason="search_tool") from None
        raise
    hits = []
    for row in answer.get("eintraege") or []:
        if not isinstance(row, dict):
            continue
        partner_id, name = _safe_id(row.get("id")), row.get("name")
        if not partner_id or not isinstance(name, str) or not name.strip():
            continue
        number = row.get("nummer")
        number = str(number) if isinstance(number, (str, int)) else ""
        hits.append(PartnerHit(id=partner_id, number=number[:40], name=name.strip()[:NAME_MAX]))
    exact = [hit for hit in hits if hit.number and hit.number == reference]
    return exact if len(exact) == 1 else hits[:KIGIS_SEARCH_LIMIT]


def import_kigis_partner(partner_id: str, *, context: str, by_user) -> ImportResult:
    """Read one KiGis partner (``partner_abrufen``) and propose its organization, contacts and
    active projects with their relations. Run again, it finds what it created before."""
    partner_id = _safe_id(partner_id)
    if not partner_id:
        raise EntityError("Not a KiGis partner id.", reason="partner_id")
    context = clean_context(context)
    answer = _kigis_read(
        KIGIS_PARTNER_TOOL, {"partner_id": partner_id, "umfang": "standard"}, by_user=by_user
    )
    partner = answer.get("partner") if isinstance(answer.get("partner"), dict) else {}
    if _safe_id(partner.get("id")) != partner_id or not isinstance(partner.get("name"), str):
        raise EntityError("KiGis returned no such partner.", reason="kigis_error")
    source = f"kigis:partner:{partner_id}"
    result = ImportResult()
    with transaction.atomic():
        org = _obtain(
            by_user,
            kind=Entity.Kind.ORGANIZATION,
            name=partner["name"],
            context=context,
            ids=[("kigis:partner", partner_id)],
            emails=[a for a in (_email(partner.get(k)) for k in ("email", "rechnungs_email")) if a],
            source_urn=source,
            result=result,
        )
        result.entity = org
        for contact in answer.get("kontakte") or []:
            if not isinstance(contact, dict) or contact.get("aktiv") is False:
                continue
            contact_id, name = _safe_id(contact.get("id")), _contact_name(contact)
            if not contact_id or not name:
                continue
            person = _obtain(
                by_user,
                kind=Entity.Kind.PERSON,
                name=name,
                context=context,
                ids=[("kigis:kontakt", contact_id)],
                emails=[a for a in [_email(contact.get("email"))] if a],
                source_urn=source,
                result=result,
            )
            result.relations += _propose_relation(
                person,
                EntityRelation.Relation.WORKS_AT,
                org,
                origin=EntityRelation.Origin.KIGIS,
                source_urn=source,
                external_id=contact_id,
            )
        for project in answer.get("aktive_projekte") or []:
            if not isinstance(project, dict):
                continue
            project_id, name = _safe_id(project.get("id")), project.get("name")
            if not project_id or not isinstance(name, str) or not name.strip():
                continue
            entity = _obtain(
                by_user,
                kind=Entity.Kind.PROJECT,
                name=name,
                context=context,
                ids=[("kigis:projekt", project_id)],
                emails=[],
                source_urn=source,
                result=result,
            )
            result.relations += _propose_relation(
                entity,
                EntityRelation.Relation.PROJECT_OF,
                org,
                origin=EntityRelation.Origin.KIGIS,
                source_urn=source,
                external_id=project_id,
            )
        _record(
            "entity_import",
            org,
            by_user=by_user,
            details={
                "system": "kigis",
                "created": result.created,
                "reused": result.reused,
                "relations": result.relations,
                "suggestions": result.suggestions,
            },
        )
    return result


def agira_projects(by_user) -> list[dict] | str:
    return agira_project_list(by_user)


def link_agira_project(entity: Entity, project_id: int, *, by_user) -> Entity:
    """Give a project entity its Agira project, picked from Agira's list and checked against
    it. The id is the stable identifier Agira's issues are matched by."""
    if entity.kind != Entity.Kind.PROJECT:
        raise EntityError("Only a project has an Agira project.", reason="kind")
    projects = agira_project_list(by_user)
    if isinstance(projects, str):
        raise EntityError(f"Agira projects {projects}.", reason="agira_unavailable")
    if not any(p["id"] == project_id for p in projects):
        raise EntityError("Unknown Agira project.", reason="agira_project")
    holder = read.find(entity.on_behalf_of, "agira:project", str(project_id))
    if holder is not None and holder.pk != read.root(entity).pk:
        raise EntityError("Another project has this Agira project.", reason="identifier_taken")
    if _add_identifier(entity, "agira:project", str(project_id), f"agira:project:{project_id}"):
        _record(
            "entity_identifier_added", entity, by_user=by_user, details={"scheme": "agira:project"}
        )
    return entity


# --- relations ---------------------------------------------------------------------------


def relate(entity: Entity, relation: str, target: Entity, *, by_user) -> EntityRelation:
    """The person relates two entities; the relation is confirmed. Kinds must fit the relation;
    the two may carry different context labels."""
    entity, target = read.root(entity), read.root(target)
    kinds = RELATION_KINDS.get(relation)
    if kinds is None:
        raise EntityError("Unknown relation.", reason="relation")
    if (entity.kind, target.kind) != kinds:
        raise EntityError("The kinds do not fit this relation.", reason="kind")
    if entity.on_behalf_of_id != target.on_behalf_of_id:
        raise EntityError("Unknown entity.", reason="relation")
    if entity.pk == target.pk:
        raise EntityError("An entity cannot relate to itself.", reason="self")
    with transaction.atomic():
        row, _ = EntityRelation.objects.update_or_create(
            entity=entity,
            relation=relation,
            target_urn=str(target.urn),
            defaults={
                "state": EntityRelation.State.CONFIRMED,
                "decided_at": timezone.now(),
            },
            create_defaults={
                "state": EntityRelation.State.CONFIRMED,
                "origin": EntityRelation.Origin.PERSON,
                "decided_at": timezone.now(),
            },
        )
        _record("entity_related", entity, by_user=by_user, details={"relation": relation})
    return row


def link_item(entity: Entity, item_urn: str, *, by_user) -> EntityRelation:
    """The person says an item (a promise, a matter, a support case) concerns the entity."""
    entity = read.root(entity)
    if not item_urn.startswith(("jeeves:commitment:", "jeeves:matter:", "jeeves:support:")):
        raise EntityError("Only promises, matters and support cases are linked.", reason="item")
    with transaction.atomic():
        row, _ = EntityRelation.objects.update_or_create(
            entity=entity,
            relation=EntityRelation.Relation.CONCERNS,
            target_urn=item_urn,
            defaults={"state": EntityRelation.State.CONFIRMED, "decided_at": timezone.now()},
            create_defaults={
                "state": EntityRelation.State.CONFIRMED,
                "origin": EntityRelation.Origin.PERSON,
                "decided_at": timezone.now(),
            },
        )
        _record("entity_item_linked", entity, by_user=by_user, details={"item": item_urn})
    return row


def unlink_item(entity: Entity, item_urn: str, *, by_user) -> int:
    """The person takes back that an item concerns the entity. The link is dismissed, not
    deleted. Returns how many links were taken back."""
    entity = read.root(entity)
    count = (
        read.relations(entity)
        .filter(
            entity_id__in=read.group_ids(entity),
            relation=EntityRelation.Relation.CONCERNS,
            target_urn=item_urn,
        )
        .exclude(state=EntityRelation.State.DISMISSED)
        .update(state=EntityRelation.State.DISMISSED, decided_at=timezone.now())
    )
    if count:
        _record("entity_item_unlinked", entity, by_user=by_user, details={"item": item_urn})
    return count


def delete(entity: Entity, *, by_user) -> int:
    """The person deletes an entity: the entity, the entities merged into it, their ids,
    mail addresses and relations, and the relations of other entities that point at them.
    The items themselves (mails, promises, matters) and the business applications are not
    touched. A later import may create the entity again. Returns how many entities went."""
    entity = read.root(entity)
    with transaction.atomic():
        ids = read.group_ids(entity)
        urns = [f"jeeves:entity:{pk}" for pk in ids]
        relations = EntityRelation.objects.filter(Q(entity_id__in=ids) | Q(target_urn__in=urns))
        details = {
            "kind": entity.kind,
            "entities": len(ids),
            "identifiers": EntityIdentifier.objects.filter(entity_id__in=ids).count(),
            "relations": relations.count(),
        }
        _record("entity_deleted", entity, by_user=by_user, details=details)
        relations.delete()
        EntityIdentifier.objects.filter(entity_id__in=ids).delete()
        # Children first: ``merged_into`` protects the root while they point at it.
        Entity.objects.filter(pk__in=ids).exclude(pk=entity.pk).delete()
        Entity.objects.filter(pk=entity.pk).delete()
    return len(ids)


def _relation(pk: int, user) -> EntityRelation:
    row = (
        EntityRelation.objects.select_for_update()
        .select_related("entity")
        .filter(pk=pk, entity__on_behalf_of=user)
        .first()
    )
    if row is None:
        raise EntityError("Unknown relation.", reason="relation")
    return row


def decide(relation_pk: int, *, confirm: bool, by_user) -> EntityRelation:
    """Confirm or dismiss a relation. Confirming a ``same_as`` suggestion merges the two."""
    with transaction.atomic():
        row = _relation(relation_pk, by_user)
        if row.relation == EntityRelation.Relation.SAME_AS and confirm:
            other = read.target(row)
            if other is None:
                raise EntityError("The other entity is gone.", reason="relation")
            merge(read.root(row.entity), other, by_user=by_user)
            row.refresh_from_db()
            return row
        row.state = EntityRelation.State.CONFIRMED if confirm else EntityRelation.State.DISMISSED
        row.decided_at = timezone.now()
        row.save(update_fields=["state", "decided_at"])
        _record(
            "entity_relation_confirmed" if confirm else "entity_relation_dismissed",
            row.entity,
            by_user=by_user,
            details={"relation": row.relation},
        )
    return row


def confirm(entity: Entity, *, by_user) -> Entity:
    if entity.state != Entity.State.CONFIRMED:
        entity.state = Entity.State.CONFIRMED
        entity.save(update_fields=["state", "updated_at"])
        _record("entity_confirmed", entity, by_user=by_user)
    return entity


def edit(entity: Entity, *, by_user, name: str, notes: str, contexts=None) -> Entity:
    """The person edits name, notes and, if given, the context labels (at least one)."""
    entity.name, entity.notes = _name(name), (notes or "")[:5000]
    fields = ["name", "notes", "updated_at"]
    if contexts is not None:
        entity.contexts = clean_contexts(contexts)
        fields.append("contexts")
    entity.save(update_fields=fields)
    _record("entity_edited", entity, by_user=by_user)
    return entity


# --- merge, undo, split ------------------------------------------------------------------


def merge(entity: Entity, into: Entity, *, by_user) -> Entity:
    """Merge ``entity`` into ``into``. Nothing moves: ``entity`` points at ``into`` and is shown
    as part of it until the merge is undone."""
    entity, into = read.root(entity), read.root(into)
    if entity.pk == into.pk:
        raise EntityError("Already the same entity.", reason="self")
    if entity.on_behalf_of_id != into.on_behalf_of_id:
        raise EntityError("Unknown entity.", reason="relation")
    if entity.kind != into.kind:
        raise EntityError("Only entities of one kind are merged.", reason="kind")
    with transaction.atomic():
        entity = Entity.objects.select_for_update().get(pk=entity.pk)
        entity.merged_into, entity.merged_at = into, timezone.now()
        entity.save(update_fields=["merged_into", "merged_at", "updated_at"])
        pair = Q(entity=entity, target_urn=str(into.urn)) | Q(
            entity=into, target_urn=str(entity.urn)
        )
        EntityRelation.objects.filter(pair, relation=EntityRelation.Relation.SAME_AS).update(
            state=EntityRelation.State.CONFIRMED, decided_at=timezone.now()
        )
        _record("entity_merged", into, by_user=by_user, details={"merged": str(entity.urn)})
    return into


def unmerge(entity: Entity, *, by_user) -> Entity:
    """Undo a merge: ``entity`` stands on its own again with everything it brought. The pair is
    kept apart (the ``same_as`` suggestion is dismissed), so it is not suggested again."""
    with transaction.atomic():
        entity = Entity.objects.select_for_update().get(pk=entity.pk)
        if entity.merged_into_id is None:
            raise EntityError("The entity is not merged.", reason="not_merged")
        into = Entity.objects.get(pk=entity.merged_into_id)
        entity.merged_into, entity.merged_at = None, None
        entity.save(update_fields=["merged_into", "merged_at", "updated_at"])
        pair = Q(entity=entity, target_urn=str(into.urn)) | Q(
            entity=into, target_urn=str(entity.urn)
        )
        updated = EntityRelation.objects.filter(
            pair, relation=EntityRelation.Relation.SAME_AS
        ).update(state=EntityRelation.State.DISMISSED, decided_at=timezone.now())
        if not updated:
            EntityRelation.objects.create(
                entity=entity,
                relation=EntityRelation.Relation.SAME_AS,
                target_urn=str(into.urn),
                state=EntityRelation.State.DISMISSED,
                origin=EntityRelation.Origin.PERSON,
                decided_at=timezone.now(),
            )
        _record("entity_unmerged", into, by_user=by_user, details={"unmerged": str(entity.urn)})
    return entity


def split(entity: Entity, *, name: str, identifier_ids=(), relation_ids=(), by_user) -> Entity:
    """Move the picked identifiers and relations of ``entity`` (its own rows, not those of an
    entity merged into it: undo that merge instead) to a new entity of the same kind and
    context."""
    identifier_ids = {int(i) for i in identifier_ids}
    relation_ids = {int(i) for i in relation_ids}
    if not identifier_ids and not relation_ids:
        raise EntityError("Pick what moves to the new entity.", reason="empty")
    with transaction.atomic():
        entity = Entity.objects.select_for_update().get(pk=entity.pk)
        identifiers = EntityIdentifier.objects.filter(entity=entity, pk__in=identifier_ids)
        relations = EntityRelation.objects.filter(entity=entity, pk__in=relation_ids)
        if identifiers.count() != len(identifier_ids) or relations.count() != len(relation_ids):
            raise EntityError("Only the entity's own rows can move.", reason="rows")
        new = Entity.objects.create(
            kind=entity.kind,
            name=_name(name),
            contexts=list(entity.contexts or []),
            state=Entity.State.CONFIRMED,
            on_behalf_of=entity.on_behalf_of,
        )
        identifiers.update(entity=new)
        relations.update(entity=new)
        EntityRelation.objects.create(
            entity=new,
            relation=EntityRelation.Relation.SAME_AS,
            target_urn=str(entity.urn),
            state=EntityRelation.State.DISMISSED,
            origin=EntityRelation.Origin.PERSON,
            decided_at=timezone.now(),
        )
        _record(
            "entity_split",
            entity,
            by_user=by_user,
            details={
                "new": str(new.urn),
                "identifiers": sorted(identifier_ids),
                "relations": sorted(relation_ids),
            },
        )
    return new


# --- the customer view ---------------------------------------------------------------------


def _fact(kind: str, title: str, *, path: str = "", url: str = "", at=None, origin: str = ""):
    return {"kind": kind, "title": title, "path": path, "url": url, "at": at, "origin": origin}


def _related(entity: Entity, relation: str, *, incoming: bool) -> list[dict]:
    """Entities related to ``entity`` by ``relation`` (not dismissed), with their relation row."""
    rows = []
    for row in (
        read.relations(entity)
        .filter(relation=relation)
        .exclude(state=EntityRelation.State.DISMISSED)
    ):
        own = read.root(row.entity).pk == entity.pk
        if incoming and own or not incoming and not own:
            continue
        other = read.root(row.entity) if incoming else read.target(row)
        if other is None or other.pk == entity.pk:
            continue
        rows.append({"entity": other, "relation": row})
    return rows


def _people_and_projects(entity: Entity) -> dict:
    if entity.kind == Entity.Kind.ORGANIZATION:
        return {
            "contacts": _related(entity, EntityRelation.Relation.WORKS_AT, incoming=True),
            "projects": _related(entity, EntityRelation.Relation.PROJECT_OF, incoming=True),
            "organizations": [],
            "members": [],
        }
    if entity.kind == Entity.Kind.PROJECT:
        return {
            "contacts": [],
            "projects": [],
            "organizations": _related(entity, EntityRelation.Relation.PROJECT_OF, incoming=False),
            "members": _related(entity, EntityRelation.Relation.MEMBER_OF, incoming=True),
        }
    return {
        "contacts": [],
        "projects": _related(entity, EntityRelation.Relation.MEMBER_OF, incoming=False),
        "organizations": _related(entity, EntityRelation.Relation.WORKS_AT, incoming=False),
        "members": [],
    }


def _circle(entity: Entity, related: dict) -> list[Entity]:
    """The entity and the confirmed people and projects around it, whose ids and addresses
    count for its facts (a customer's invoices, its contacts' mail)."""
    circle = [entity]
    for key in ("contacts", "projects", "members"):
        for row in related[key]:
            if row["relation"].state == EntityRelation.State.CONFIRMED:
                circle.append(row["entity"])
    return circle


def _ids(circle: list[Entity], scheme: str) -> set[str]:
    values: set[str] = set()
    for entity in circle:
        values.update(read.external_ids(entity, scheme))
    return values


def _linked(entity: Entity, prefix: str) -> list[str]:
    return [
        row.target_urn
        for row in read.relations(entity, states=[EntityRelation.State.CONFIRMED]).filter(
            relation=EntityRelation.Relation.CONCERNS, target_urn__startswith=prefix
        )
    ]


def _pks(urns: list[str]) -> list[int]:
    return [int(u.rsplit(":", 1)[1]) for u in urns if u.rsplit(":", 1)[1].isdigit()]


def _invoices(user, partners: set[str], today) -> dict:
    notices = [
        n
        for n in Notice.objects.filter(
            on_behalf_of=user, source="kigis-invoices", resolved_at__isnull=True
        )
        if partners and (n.data or {}).get("partner_id") in partners
    ]
    rows = _rows(notices, today)
    return {
        "rows": rows,
        "totals": invoice_totals(rows),
        "seen_at": max((n.last_seen_at for n in notices), default=None),
    }


def _open_issues(user, entity: Entity, circle, addresses: set[str]) -> list[dict]:
    rows = []
    agira = _ids(circle, "agira:project")
    if agira:
        for notice in Notice.objects.filter(
            on_behalf_of=user, source="agira-items", resolved_at__isnull=True
        ).order_by("-last_seen_at"):
            if str((notice.data or {}).get("project_id") or "") in agira:
                rows.append(
                    _fact(
                        "agira",
                        notice.title,
                        url=notice.url,
                        at=notice.last_seen_at,
                        origin="Agira (Stand der Kachel)",
                    )
                )
    tasks = _ids(circle, "kigis:partner")
    if tasks:
        for notice in Notice.objects.filter(
            on_behalf_of=user, source="kigis-tasks", resolved_at__isnull=True
        ):
            if (notice.data or {}).get("partner_id") in tasks:
                rows.append(
                    _fact(
                        "kigis-task",
                        notice.title,
                        url=notice.url,
                        at=notice.last_seen_at,
                        origin="KiGis-Aufgabe (Stand der Kachel)",
                    )
                )
    matter_urns = _linked(entity, "jeeves:matter:")
    case_pks = _pks(_linked(entity, "jeeves:support:"))
    cases = SupportCase.objects.filter(on_behalf_of=user, status__in=SupportCase.OPEN).filter(
        Q(pk__in=case_pks) | Q(matter_urn__in=matter_urns)
    )
    for case in cases.order_by("-created_at")[:SHOWN]:
        rows.append(
            _fact(
                "support",
                str(case),
                path=reverse("web:support_case", args=[case.pk]),
                at=case.created_at,
                origin="Support-Fall, verknüpft",
            )
        )
    return rows[: SHOWN * 2]


def _promises(user, entity: Entity, circle, addresses: set[str]) -> list[dict]:
    labels = read.labels(entity)
    linked = set(_pks(_linked(entity, "jeeves:commitment:")))
    rows = []
    open_rows = Commitment.objects.filter(on_behalf_of=user, status__in=Commitment.OPEN)
    names = {e.name.casefold() for e in circle}
    for commitment in open_rows.select_related("matter").order_by("due_on", "pk"):
        matter = commitment.matter
        if matter is not None and not set(labels) & set(matter.contexts or []):
            if commitment.pk not in linked:
                continue
        counterparty = commitment.counterparty.casefold().strip()
        if commitment.pk in linked:
            origin, suggested = "Von dir verknüpft", False
        elif counterparty in names or counterparty in addresses:
            origin, suggested = "„Wer“ passt zum Namen", True
        else:
            continue
        rows.append(
            {
                **_fact(
                    "promise",
                    commitment.what,
                    path=reverse("web:commitment", args=[commitment.pk]),
                    at=commitment.due_on,
                    origin=origin,
                ),
                "commitment": commitment,
                "suggested": suggested,
                "urn": str(commitment.urn),
            }
        )
    return rows[: SHOWN * 2]


def _communication(entity: Entity, addresses: set[str], now) -> list[dict]:
    """Mail from and to the addresses, only through mailboxes that share a label with the
    entity."""
    labels = read.labels(entity)
    if not addresses or not labels:
        return []
    boxes = Q()
    for label in labels:
        boxes |= Q(mailbox__contexts__contains=[label])
    since = now - timedelta(days=MAIL_DAYS)
    received = Q()
    sent = Q()
    for address in addresses:
        received |= Q(sender__iexact=address)
        sent |= Q(recipient__iexact=address)
    rows = []
    for mail in (
        MailMessage.objects.filter(received, received_at__gte=since)
        .filter(boxes)
        .order_by("-received_at")[:SHOWN]
    ):
        rows.append(
            _fact(
                "mail",
                mail.subject or "(ohne Betreff)",
                path=reverse("web:source", args=[str(mail.urn)]),
                at=mail.received_at,
                origin=f"Mail von {mail.sender}",
            )
        )
    for mail in (
        SentMail.objects.filter(sent, sent_at__gte=since).filter(boxes).order_by("-sent_at")[:SHOWN]
    ):
        rows.append(
            _fact(
                "sent",
                mail.subject or "(ohne Betreff)",
                path=reverse("web:follow_ups") + f"#gesendet-{mail.pk}",
                at=mail.sent_at,
                origin=f"Gesendet an {mail.recipient}",
            )
        )
    far = now - timedelta(days=3650)
    rows.sort(key=lambda r: r["at"] or far, reverse=True)
    return rows[:SHOWN]


def _matters(user, entity: Entity) -> list[Matter]:
    return list(
        Matter.objects.filter(
            on_behalf_of=user, pk__in=_pks(_linked(entity, "jeeves:matter:"))
        ).order_by("-updated_at")
    )


def suggestions(entity: Entity) -> list[dict]:
    """Open ``same_as`` suggestions of the entity, each with the other entity."""
    rows = []
    for row in read.relations(entity, states=[EntityRelation.State.CANDIDATE]).filter(
        relation=EntityRelation.Relation.SAME_AS
    ):
        mine = read.root(row.entity).pk == entity.pk
        other = read.target(row) if mine else read.root(row.entity)
        if other is not None and other.pk != entity.pk:
            rows.append({"relation": row, "entity": other})
    return rows


def overview(entity: Entity, user, *, now: datetime | None = None) -> dict:
    """The entity's page: who and what belongs to it and the facts around it, each with where
    it comes from. Mail only from mailboxes sharing a label; no business application is
    called."""
    now = now or timezone.now()
    entity = read.root(entity)
    related = _people_and_projects(entity)
    circle = _circle(entity, related)
    addresses: set[str] = set()
    for member in circle:
        if member.kind == Entity.Kind.PERSON or member.pk == entity.pk:
            addresses.update(read.emails(member))
    return {
        "entity": entity,
        "labels": read.labels(entity),
        "identifiers": list(read.identifiers(entity).select_related("entity")),
        "merged": list(Entity.objects.filter(merged_into=entity).order_by("name")),
        "suggestions": suggestions(entity),
        **related,
        "invoices": _invoices(user, _ids(circle, "kigis:partner"), timezone.localdate(now)),
        "issues": _open_issues(user, entity, circle, addresses),
        "promises": _promises(user, entity, circle, addresses),
        "communication": _communication(entity, addresses, now),
        "matters": _matters(user, entity),
        "own_relations": list(
            EntityRelation.objects.filter(entity=entity).exclude(
                relation=EntityRelation.Relation.SAME_AS
            )
        ),
    }
