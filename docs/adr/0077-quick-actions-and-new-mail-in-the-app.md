# ADR 0077: The quick actions tile offers fixed shortcuts; a new mail can be written in the app

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0027, ADR 0074

## Context

The dashboard tile "Schnellaktionen" listed only skills and agents marked `quick_action: true`.
Such a skill must run without any input, and none of the repository skills does: each needs a
mail, an upload, a todo or a matter. The tile was therefore always empty. The things Christian
starts from nothing, often on the phone, already exist as pages but were several clicks away:
searching the context, handing over a file, creating a matter, writing a skill in the Studio.
Writing a new mail was only possible from the chat (`propose_mail`, ADR 0074).

## Decision

- **Fixed shortcuts, in the template, no model.** The tile always shows a context search field
  and four buttons: "Neue Mail", "Datei übergeben" (opens the file picker of the upload bar, on
  the phone also the camera), "Neuer Vorgang" and "Skill erstellen". They only link to existing
  pages or controls; nothing runs before the person acts there.
- **Skill and agent quick actions stay** and are listed after the shortcuts, unchanged: only
  names marked `quick_action` run, without inputs (ADR 0027).
- **"Neue Mail" goes through `jeeves.orchestration.outgoing_mail`**, the one place that builds
  a mail to send (ADR 0074), with `origin="app"`. The person picks the mailbox from the sender
  list (a named sender, never guessed) and types the one recipient and subject. The result is the
  same category C proposal as from the chat: shown with sender, recipient and subject, body
  editable as HTML (ADR 0073), sent once after approval in the app, behind the tool gate.

## Consequences

- The tile is never empty; on a phone the buttons form a two-column grid.
- A new skill that should be a button still needs `quick_action: true` and no required input.
- Rejected: a skill quick action "Neue Mail" (the recipient would come from a model's input, which
  rules out targets from model output); a second compose path beside `outgoing_mail` (two places
  that send mail); a plain link to Outlook (wrong mailbox and no signature, the problem ADR 0074
  solved).
