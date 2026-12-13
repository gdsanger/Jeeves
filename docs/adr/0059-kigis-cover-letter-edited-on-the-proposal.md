# ADR 0059: The KiGis cover letter is written by KiGis and edited on the proposal

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0058

## Context

The first send proposal (ADR 0058) showed KiGis' cover text "Guten Tag, anbei erhalten Sie die
Rechnung …" without the contact's name and without a closing, and the only way to change it was
the generic "Korrigieren" box under the action's JSON, which Christian did not find.

## Decision

- **KiGis writes the better text**, not Jeeves (KiGis PR, `verkauf.services.mail_vorschlag`):
  the contact is the one on the document, else the one active contact of the customer whose
  address is the single recipient; with `Kontakt.duzen` the text is "Hallo Vorname" in the du
  form, else "Sehr geehrte/r Frau/Herr Nachname" or neutral; the subject of the document is
  named; it closes with "Viele Grüße" or "Mit freundlichen Grüßen", followed by name and company
  from the CI unless a mail signature is configured (the send appends that itself). The
  contract run's automatic sending uses the same text.
- **The proposal page edits the mail in place**: subject and cover text are form fields in
  "Versand aus KiGis"; "Freigeben und senden" stores what the person left there (only `betreff`
  and `text`, never the document id) and approves in one step, checked against the fingerprint
  the page showed. "Nur Anschreiben speichern" stores without sending. The action's JSON is
  folded away; the generic "Freigeben" is not offered for this proposal.

Not chosen: a Jeeves skill that writes the text with a model, because the facts (contact,
du/Sie, amount, subject, closing) are structured data in KiGis and code gets them right every
time, at no cost and without waiting; and because a better text in KiGis also helps the
contract run's automatic sending and KiGis' own UI. A model may still come later for a personal
note, as a suggestion on the field.

## Consequences

- A proposal created before the KiGis change keeps the old text: edit it, or reject it and
  prepare it again from the notice.
