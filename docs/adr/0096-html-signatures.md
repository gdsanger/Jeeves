# ADR 0096: A mailbox signature may be HTML

- Status: Accepted
- Date: 2026-12-16
- Refines: ADR 0055, ADR 0073

## Context

The mailbox signature (`Mailbox.signature`) was plain text only: `m365._with_signature` escaped
it. Christian pasted his Outlook HTML signature (layout table, inline styles) into the field, and
a reply went out with the signature as visible HTML source.

## Decision

- `mail_html.signature` turns the signature into HTML. A signature holding a real tag
  (`<table`, `<span`, `<br>` …, not `Name <name@example.com>`) counts as HTML and is cleaned with
  a wider allow-list than the body: layout tables, `span`/`font`/`hr`, a fixed set of table
  attributes and inline styles limited to text and box properties (`color`, `font-*`, `padding`,
  `background-color`, `border*`, …). Images, scripts, forms, classes, ids and every other style
  property are dropped. Plain text is escaped as before.
- The signature is typed by a person in the app, never by a model; the body keeps its narrow
  allow-list (ADR 0073).
- A new mail or draft whose body is plain text but whose mailbox signature is HTML is sent as
  HTML (body escaped, line breaks as `<br>`), so the signature never arrives as source.

## Consequences

- Images stay out: a logo has to be styled text (as the ISARtec signature does). Allowing
  `https` images would load remote content in the recipient's client; not needed now.
- Not X, because Y: no separate "HTML signature" field, because one field that detects HTML is
  simpler for the person and keeps plain signatures unchanged.
