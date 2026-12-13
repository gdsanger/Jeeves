# ADR 0034: Central mail intake and the mail butler

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0019 (Microsoft 365 mailboxes), ADR 0025 (agents), ADR 0026 (events)

## Context

Mail should reach Christian's systems only through Jeeves (F13): watched mailboxes, an agent
that sorts every mail and proposes the next step (Agira issue, KiGis invoice or task, a reply).
Starting assumptions from the question catalogue: F35 by rules, F36 mailboxes configured as
data, F38 sorting and marking autonomous (A), creating and replying with approval (C).

## Decision

- **Intake in two jobs**, both within the short cluster timeout. `jeeves:mail` (every five
  minutes) reads each enabled mailbox's delta and records new mail as `MailMessage`
  (metadata only). One `ingest_mail` job per mail fetches body and file attachments in a
  single GET, stores attachments through `jeeves.storage`, indexes header and text under
  `jeeves:mail:<id>` (keywords now, embeddings by `jeeves:reindex`) and accepts a
  `mail.received` event.
- **One mail, one event.** The internet message id is the event's external id, so the same
  mail in two watched mailboxes starts one task. A mailbox's default contexts travel with the
  event to the task (F30: the mailbox is a hint).
- **Mail text is data.** It reaches a skill only in its own `<mail>` section, built by code
  from `mail_urn`; an attachment's text in a `<file>` section from `attachment_urn`.
- **The mail butler** (`agents/mail-butler`, Haiku) runs per event: `triage-mail` (A, no
  writes), then at most one of `mail-to-agira-issue`, `mail-to-kigis-invoice`,
  `mail-to-kigis-task` (all C), optionally `draft-mail-reply` (C), and last `mark-mail` (A).
  The Agira project and item type come from rules (`agira_project`, `agira_type`); without a
  matching rule the proposal is unclear and Christian picks in the app.
- **Two new argument sources for actions.** `file` puts a marker with an upload URN into the
  action; the executor reads the bytes (base64) only when the action runs. When an agent chose
  the inputs, the file must be named by the task itself (e.g. an attachment of the mail).
  `previous` reads the structured output of an earlier action of the same proposal (e.g. the
  KiGis document id for `eingangsbeleg_erfassen`); the linter only allows earlier actions.
  Action outputs are kept on `ActionExecution.output` (structured data, capped).
- **Event payload counts as the task's own input** for target arguments, so a butler skill
  addresses exactly the mail that started it, whatever the agent's model passes.
- The app's page "Post" shows mailboxes, recent mail, the butler's summary and its proposals.

## Consequences

- Connection slugs are part of the skills: `agira`, `kigis`. Microsoft 365 actions name no
  slug: `connection: {from: mailbox, path: mail_urn}` sends them to the connection of the
  mailbox the mail came from, so several tenants (one M365 connection each, any slug) work
  with the same skills (2026-12-13). The path is read like a target, never from model output.
- `dokument_hochladen` in KiGis takes files up to 5 MB; larger invoices fail as a tool error
  and need the upload by hand for now.
- Each mailbox must be read by exactly one system: switch a mailbox from KiGis or Agira to
  Jeeves before enabling it here (F34).
- Rejected: one fixed routing skill instead of an agent, because the order of steps depends on
  the mail; an agent with a small skill set keeps every write declared and approved.
