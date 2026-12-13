# ADR 0052: Uploaded invoices go to KiGis; an upload can be handed on

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0027, ADR 0034, ADR 0047, ADR 0048

## Context

ADR 0048 turns an uploaded receipt into an expense claim in MoneyPlan. Its first real case was an
invoice Perculasoft had issued itself (R10008). The skill rightly answered "keine Auslage", but
Jeeves had nowhere to send the file: only mail attachments could reach KiGis
(`mail-to-kigis-invoice`), and the unclear proposal could only be closed.

KiGis already has everything the books need, behind its MCP server: `dokument_hochladen` stores a
file (base64, up to 5 MB, the same file once per tenant), `beleg_importieren` imports an outgoing
invoice PDF (embedded ZUGFeRD/XRechnung XML, else KiGis' own reading) as "zu prüfen", and
`eingangsbeleg_erfassen` records a supplier invoice as "zu prüfen" and refuses duplicates, own
outgoing invoices and non-invoices with a reason. Nothing was missing in KiGis.

## Decision

- **Two upload skills, both category C, `suggest_for: [upload]`.**
  `outgoing-invoice-to-kigis` ("Als Ausgangsrechnung nach KiGis"): `dokument_hochladen` (type
  `rechnung`), then `beleg_importieren` with the document id of the first action (`previous`).
  `incoming-invoice-to-kigis` ("Als Eingangsrechnung nach KiGis"): `dokument_hochladen`, then
  `eingangsbeleg_erfassen`. The model only checks the file and returns invoice number, partner,
  date and amount for the inbox; the one value it sets in an action is `rechnung` or `korrektur`
  for the import, constrained by the result schema. The bytes are the upload the task names, the
  file name the upload's own. No skill finalises, books or sends anything; that stays in KiGis.
- **Tenant.** KiGis tools never take a tenant; they work in the active tenant of the connection's
  user. Today Christian has one tenant (Perculasoft e.K.), so the skills accept only Perculasoft's
  invoices and answer "unclear" for GDS or private ones. A second tenant would get its own
  connection, as Microsoft 365 has one per tenant (ADR 0043), not a tenant argument.
- **Handing an upload on.** An open proposal of an upload skill offers the other upload skills
  under "Stattdessen" (`jeeves.orchestration.uploads`). The candidates come from declarations,
  as for any suggestion (ADR 0027); the inputs are rebuilt by code from the stored upload; only
  a person's click starts the chosen skill. The click closes the open proposal with the note
  "Weitergegeben: <label>" and refuses a second run while one for the same file is open.

## Alternatives not chosen

- One invoice skill choosing incoming or outgoing: actions have no conditions, and the direction
  decides which KiGis write runs. Two skills keep each proposal's actions fixed.
- The expense skill proposing the KiGis write itself: one skill would write into two systems,
  and a model output would choose the target system.
- Starting the other skill automatically when a skill answers "unclear": a model's guess would
  start work and spend money before a person looked (ADR 0027: nothing runs before the click).
- `dokument_upload_vorbereiten` plus an HTTP upload: Jeeves calls tools only through the tool
  gate; the base64 upload is enough for invoice PDFs and already used for mail attachments.
- A tenant argument in KiGis: KiGis keeps "the tenant is never a parameter" (its own rule).

## Consequences

- Setup: on the `kigis` connection, "Werkzeuge abgleichen" and classify `beleg_importieren` as
  write (`dokument_hochladen` and `eingangsbeleg_erfassen` already are for mail invoices). Until
  then the outgoing proposal stops with `unknown_tool` or as blocked.
- After an upload the dock now offers three skills; the ranking skill orders them by the file.
- Images of outgoing invoices are refused by KiGis' import (PDF only); the skill says so first.
