# ADR 0125: People, organizations and projects are connected by stable ids and carry context labels

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0046, ADR 0065, ADR 0095, ADR 0112, ADR 0119
- Issue: #131 (J16)

## Context

Jeeves knew mail addresses, KiGis partners in invoice notices, Agira projects on matters and
free-text counterparties on promises, but nothing that said "these belong to one customer".
Answering "what is open with Müller GmbH?" meant reading four pages. Joining by name is the
obvious shortcut and the dangerous one: two contacts called "Anna Maier" are two people, and
a private friend who also works for a customer must not pull private mail into a business view.

## Decision

- **Model.** `Entity` (person, organization, project) in `jeeves.context`, each with one or
  more context labels (`contexts`, like matters and mailboxes). `EntityIdentifier` holds stable
  ids (`kigis:partner`, `kigis:kontakt`, `kigis:projekt`, `agira:project`), unique per person,
  scheme and value whatever the labels, and mail
  addresses, which several entities may share (one owner's companies often use one address,
  and a company may share it with its owner). `EntityRelation` holds typed relations (`works_at`, `member_of`, `project_of`,
  `concerns` for items such as promises, matters and support cases, `same_as` for merge
  suggestions) with state (candidate, confirmed, dismissed), origin, source URN, external id
  and validity, unique per entity, relation and target.
- **One writer.** Only `jeeves.orchestration.entities` writes; `jeeves.context.entities`
  reads. Every change is audited with metadata only.
- **Contexts are labels** (revised 2026-12-20, F30). A project Perculasoft was ordered for
  whose end customer belongs to GDS belongs to both. One stable id names one entity; an import
  under another context adds its label to the entity it finds. The person edits the labels
  (at least one). Relations and merges across labels are allowed; a merged group carries the
  union of its labels. The customer view reads mail only from mailboxes that share a label with
  the entity, and promises tied to a matter that shares none are left out. Listing and global
  search filter by one label. Migration: the one context became the first label; an id held in
  two contexts now names the earliest entity, the other is merged into it (undoable).
- **Stable ids before names.** An import looks an entity up by the application's id. Only a
  person is then looked up by mail address, and only if exactly one person
  holds it, whatever its labels: a person who is a contact of several organizations (one KiGis contact id each)
  stays one person with a relation to each. Organizations and projects are never matched by
  mail address, so companies sharing an address stay apart. A person's address is refused
  for a second person typed by hand. A name match never reuses an entity: it creates a new one and a `same_as`
  suggestion the person merges or keeps apart ("Getrennt lassen" is not asked again).
- **Imports propose.** "Aus KiGis lesen" reads one partner through the read tool
  `partner_abrufen` on a click: the organization, its active contacts and active projects,
  created as candidates with candidate relations. A repeated import finds the same rows and
  writes nothing new; a dismissed relation stays dismissed. Agira projects are linked to a
  project entity from Agira's own list (`list_projects`), checked against it. Nothing is
  written to KiGis or Agira. The person names the partner the way KiGis shows it: by partner
  number or name, looked up through the read tool `partner_suchen` (an exact partner number
  is the one partner meant; several hits are offered for the person to pick, nothing is
  imported before that click), or by its KiGis id, which needs no lookup.
- **Taking back and deleting.** The person takes back any relation, also a confirmed one,
  and any item link; the row is dismissed, not deleted, so a repeated import does not bring
  it back. An entity can be deleted by a confirmed click: with the entities merged into it,
  their ids, mail addresses and relations, and the relations of others pointing at them. The
  items (mails, promises, matters) and the business applications are not touched; the audit
  entry keeps counts only. A later import may create the entity again.
- **Reversible merge, explicit split.** A merge only sets `merged_into`; identifiers and
  relations stay where they are and are read over the group. Undoing it clears the pointer and
  both histories are back. A split moves the identifiers and relations the person picks to a
  new entity.
- **Customer view.** `overview` builds contacts, projects, open invoices (KiGis invoice
  snapshot by `partner_id`, totals per currency as on the tile), open issues (Agira items of
  linked Agira projects, KiGis tasks of the partner, linked support cases), promises (linked,
  or suggested when "Wer" equals a name or address) and recent mail, each with its origin. It
  calls no business application; only confirmed contacts and projects widen the facts.
- Board notices now keep the referenced ids (`partner_id` on KiGis invoices and tasks,
  `project_id` on Agira items); they fill on the next poll.

## Consequences

- Contact suggestions for meetings (ADR 0123) and the weekly review (J17) can group by a
  confirmed customer instead of by text.
- Only KiGis partners are imported in this step. Agira people, Outlook contacts and automatic
  imports are later decisions, after the import of one customer has been reviewed.
- Labels are the person's: an import only adds one, never removes one.

## Alternatives considered

- Not matching by name with a similarity threshold, because a wrong merge mixes two people's
  history and the person has no cue to notice it.
- Not moving rows on merge, because then an undo would have to know which rows came from where.
- Not one entity per context (the first version), because real customers span contexts: the
  same KiGis partner became two entities and the person could not relate a Perculasoft project
  to its GDS end customer.
