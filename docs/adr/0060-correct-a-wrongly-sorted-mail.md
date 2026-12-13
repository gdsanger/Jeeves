# ADR 0060: A wrongly sorted mail can be corrected, and the correction is remembered

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0027, ADR 0030, ADR 0034, ADR 0050, ADR 0052

## Context

The mail butler sorted a GitHub payment receipt (team subscription, 8 USD, PDF attached) as
`info`; `mark-mail` (category A) ran by rule and labelled it in Outlook. It should have become an
incoming invoice of Perculasoft in KiGis. The cause was the triage prompt itself: it listed
"receipts" explicitly under `info`, and "invoice" excluded anything without an amount due.

Once a category A step has run, the inbox had no way to say "falsch eingeordnet": the proposal
was executed, and "Stattdessen" (ADR 0052) only exists for open proposals of upload skills.

## Decision

- **"Falsch eingeordnet?" on every proposal about a mail** (`jeeves.orchestration.reclassify`),
  open or done, including the mail butler's own proposal (its mail comes from the event). The
  mail is the skill run's `mail_urn`; nothing else is offered.
- **The choice comes from declarations.** Skills declare `suggest_for: [mail]` (they must accept
  `mail_urn` and require nothing else, checked by the linter): `mail-to-agira-issue`,
  `mail-to-kigis-task`, `mail-reply-draft`. For each attachment of the mail, the upload skills
  (`suggest_for: [upload]`) are offered on that attachment, so a receipt goes to
  `incoming-invoice-to-kigis` like an upload. Inputs are built by code from the stored mail and
  attachment; only attachments of the person are offered; a model never picks.
- **The chosen skill runs with normal approval**, as a user task with the mail as origin. An open
  proposal about the mail is closed with the note "Falsch eingeordnet, stattdessen: <label>".
  What already ran is not undone. A second run of the same skill for the mail is refused while
  one is open.
- **The Outlook label is corrected by running `mark-mail` again** (kind `reclassified`,
  `proposed: true`), only if the mail was marked before. It is category A as before; rules and
  the emergency stop apply as for any run.
- **Learning, two stages.** (1) The person may keep one sentence for the future, prefilled by
  code ("Mails von <sender> wie „<subject>“ sind ein Fall für <choice>, nicht für <before>.") and
  edited before the click. It is the person's own text, so it is stored with `memory.add_fact`
  as a confirmed fact and reaches the triage and every skill through the memory section.
  (2) What a fact cannot fix (a prompt, a missing skill) changes in the repository through a pull
  request and Christian's merge; this ADR does that for receipts: the triage, `mail-to-kigis-invoice`
  and `incoming-invoice-to-kigis` now count payment receipts with a billing document as invoices.

## Alternatives not chosen

- Not a model-proposed fact, because the person already decides at the click; a proposal would
  need a second click in "Gedächtnis" for the same decision.
- Not an automatic edit of `SKILL.md`, because repository skills change only through git.
- Not undoing the executed step (e.g. removing the Outlook category by code), because relabelling
  through `mark-mail` keeps the one write path and its rules.
- Not offering `mail-to-kigis-invoice` again: per attachment, `incoming-invoice-to-kigis` does the
  same and also works without the triage's attachment choice.
