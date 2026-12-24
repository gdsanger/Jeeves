# ADR 0061: Private uploads are archived in Jeeves

- Status: Accepted; the split into two skills is superseded by ADR 0145
- Date: 2026-12-13
- Refines: ADR 0024, ADR 0027, ADR 0047, ADR 0052, ADR 0056

## Context

Christian uploaded a private lab invoice (to him as a patient, not to Perculasoft). The upload
skills offered were KiGis (incoming and outgoing invoice) and MoneyPlan (expense claim). None
fits a private invoice, so the ranking skill answered "unclear" ("Keiner der Kandidaten passt")
and the file had nowhere to go. What Christian wants for such a document is to keep it: find it
again later by issuer, date or amount, without it going to a business application.

On the same proposal the line "läuft ab 20.12.2026 22:28" was read as the expiry date of the
document. It is the date until which the proposal can be approved.

## Decision

- **An upload skill `archive-private` ("Privat archivieren"), `suggest_for: [upload]`,
  category A, no actions.** It only checks that the file is a private document of Christian and
  returns kind (`rechnung`, `beleg`, `gutschrift`, `mahnung`, `vertrag`, `bescheid`,
  `sonstiges`), issuer, document date, amount and reference. A document addressed to a company
  is "unclear"; its proposal offers the other upload skills ("Stattdessen", ADR 0052).
- **Code archives** (`jeeves.orchestration.archive`, follow-up `archive_upload`), like the
  reading of an image (ADR 0047) or the qualification of a todo (ADR 0042): through
  `jeeves.context.archive_source` the upload's source gets the labels `privat` and
  `aufbewahren` (added to its own), the fields under `metadata["archive"]` and a neutral title
  built by code: "Private Rechnung · Labor Becker · 03.12.2026". The text and its chunks stay,
  so the context search finds the document as before; the filter "aufbewahren" lists the
  archive. A repeated upload of the same file keeps title, labels and fields.
- **The person's click is the approval.** The skill only runs from a click on the suggestion
  (or "Stattdessen"), it writes nothing outside Jeeves, and the result is Jeeves' own index;
  a proposal to approve the labels would ask the same question twice.
- **Neutral by design.** The title holds kind, issuer and date only and never comes from the
  model; the skill is told not to name diagnoses, treatments or other sensitive details in any
  field; the audit entry holds the run and the kind, no content.
- **`upload-suggestions` always ranks** and is told that a document addressed to Christian as a
  private person is a private document, not a case for KiGis or an expense claim.
- **Wording of the proposal deadline.** The proposal page shows "Freigabe möglich bis …"
  (pending) or "Vorschlag offen bis …" (unclear) and nothing once a proposal is closed; the
  agenda says "Freigabe endet".

## Extension: business documents (issue 185)

A company-addressed document such as an Umsatzsteuerbescheid was refused by `archive-private`
and nothing else archived it. The upload skill `archive-business` ("Geschäftsdokument
archivieren", A, no actions, same result schema) fills the gap. It reuses the follow-up
`archive_upload`, `context.archive_source` and the audit event `context.upload_archived`; code
picks the variant from the run's skill (`JEEVES_ARCHIVE_BUSINESS_SKILL`): only the label
`aufbewahren` (never `privat`), title "Bescheid · Finanzamt Landshut · 03.12.2026". Reference
and tax numbers stay in `metadata["archive"]`, never in the title, ranking reasons or audit.
"Stattdessen" on the private refusal, "Neu analysieren" and the ranked upload offers carry the
follow-up. The skill is not offered in a mail's reclassification (ADR 0060). A run that is ok
but archives nothing (source missing or removed) now fails its task instead of ending as done.
The capability catalogue lists business and private archiving separately.

## Alternatives not chosen

- A copy of the file under an archive path in S3: uploads are content-addressed and stored once
  by `jeeves.storage.service.store` (ADR 0024); a second copy would be a second way into the
  storage and would drift from the original. The file is already in the same bucket; the
  archive is the index entry that points to it.
- A category C proposal before labelling: a second click for an internal, reversible change
  (a source can be taken out of the context at any time, ADR 0056) after the person's first click.
- A booking in MoneyPlan for private invoices: possible later, as its own upload skill with a
  proposal; not part of archiving.
- Taking the model's `title`: it may carry the sensitive detail the title must avoid.
- Retention periods: still open (ADR 0056); `aufbewahren` is a label, not a deadline.
