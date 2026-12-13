# ADR 0054: KiGis invoice drafts under "Braucht dich"

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0036, ADR 0041, ADR 0046

## Context

KiGis' contract run creates outgoing invoices as drafts. They have no number yet and nobody is
told: such a draft sits in KiGis until Christian happens to look, and the customer is never
billed. Unlike a finalised invoice that waits for payment (ADR 0046, a board watch), a draft
waits for Christian: check it, finalise it, send it.

## Decision

- One more watch `kigis-drafts` in `jeeves.orchestration.notices.WATCHES` on connection `kigis`:
  `belege_suchen` with `typ=rechnung`, `status=entwurf`, one page of 100 (`naechster_cursor`
  keeps unseen notices). Same mechanism as ADR 0036: schedule `jeeves:notices`, only a tool
  classified as read, no model, a failed call changes nothing.
- It **needs you** (`needs_you=True`): its notices show under "Braucht dich" and count towards
  the core state. It stays off the KiGis tile, which lists only invoices waiting for payment.
- The notice names what a draft has: customer, invoice date, gross amount, contract number and
  subject; the title is the number if there is one, else "Rechnungsentwurf". An import that waits
  for its check (`import_status=zu_pruefen`) is a draft too and says "Import prüfen". The link
  goes to KiGis' admin page of the document, built by code like ADR 0046.
- The notice resolves by itself once KiGis no longer lists the document as a draft (finalised or
  discarded).
- The person may hide a draft notice ("Ausblenden", same lifecycle as ADR 0041): it stays hidden
  while KiGis lists it as a draft. The button is not called "Verwerfen", because in KiGis that
  word discards the document itself. Nothing is written to KiGis.

Not chosen: finalising and sending from Jeeves (`beleg_festschreiben`, `beleg_senden`) in this
step. It would be a skill with declared actions and approval (category C); the notice alone
already closes the gap, and checking a draft is done in KiGis anyway. Correction drafts
(`typ=korrektur`) are not polled: they are created by hand, not by a run, so the person knows
about them; the parser accepts them should the filter widen.

## Consequences

- Setup: none beyond ADR 0046. If `belege_suchen` is already classified as read, draft notices
  appear with the next `jeeves:notices` run.
- A follow-up "Festschreiben und senden" would come as a skill proposal on the notice, with
  approval, never as an automatic action.
