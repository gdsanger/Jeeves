# ADR 0098: Files are attached to a mail before approval, by a person

- Status: Proposed
- Date: 2026-12-16
- Refines: ADR 0024, ADR 0034, ADR 0073, ADR 0074, ADR 0077

## Context

A mail from the chat or written in the app ("Neue Mail") is a category C proposal that Jeeves
sends once Christian approves it (ADR 0074, ADR 0077). The proposal page lets him edit the body
(ADR 0073), but a file could not go along: a payment confirmation to an authority went out
without the receipt it mentioned.

## Decision

- On the proposal page a person uploads files for a pending mail that is sent at once
  (`send_mail`, `reply_to_mail`, `send_forward`) and removes them again; "Neue Mail" takes files
  as well. Files are stored through `jeeves.storage.service.store` like every upload, but they
  are not indexed and get no skill offers: they are only what goes along with this mail.
- The files go into the action as the argument `attachments`, a list of `{name, file}` whose
  `file` is an upload marker (`{"$file": "jeeves:upload:<id>"}`). The proposal holds no bytes;
  the approval service reads them only when the action runs. Uploads are content-addressed, so
  the fingerprint (which covers the markers) pins the exact bytes.
- `attachments` is a **target argument** of the three tools. The skill runner therefore refuses
  it from model output, and the approval service resolves markers inside a list only in a
  target argument, so no model can pick a stored file to send. Adding or removing a file
  changes the fingerprint; an older view can no longer approve.
- Graph's allow-list gains exactly these shapes: `sendMail` with one to ten file attachments,
  and `/reply` and `/forward` with `message` holding nothing but one to ten file attachments
  (no recipients of its own, so a reply still goes to the sender only).
- At most ten files per mail, together at most `JEEVES_MAIL_ATTACHMENT_MAX_BYTES` (3 MB): Graph
  refuses a request above about 4 MB, and base64 grows the bytes by a third.

## Consequences

- After the deploy the three tools have a new schema: "Werkzeuge abrufen" on each Microsoft 365
  connection and classify them again, otherwise the tool gate refuses them.
- Larger files would need a Graph upload session (draft, chunked upload outside Graph's API
  host, send). Not now; the limit is shown on the page.
- Not X, because Y: no file argument for `propose_mail` over MCP, because the chat cannot hand
  bytes to Jeeves and naming a stored file there would let a model choose what is sent; the
  person attaches on the proposal page. Not for drafts (`draft_mail`, `draft_reply`,
  `forward_mail`), because a draft is finished in Outlook, where files can be added anyway.

## Amendment (2026-12-21): the file picker is part of the mail editor

The first version had the file picker in a form of its own next to the HTML editor (ADR 0073).
A person who picked a file and then pressed "Speichern und freigeben" sent the mail without it:
the browser only submits the form the button belongs to, and the page said "Ausgeführt". Now the
picker sits inside the editor's form. "Speichern und freigeben" (and "Nur Mailtext speichern")
first saves the body, then attaches the picked files, then approves the version with the files;
a refused file stops before the approval. "Anhängen" in the editor keeps the text typed so far.
Not a client-side warning only, because a check in JavaScript can be missed and the mail cannot
be called back once sent.
