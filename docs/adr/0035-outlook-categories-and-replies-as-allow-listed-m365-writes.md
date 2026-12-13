# ADR 0035: Outlook categories and replies as allow-listed Microsoft 365 writes

- Status: Accepted
- Date: 2026-12-13
- Amends: ADR 0019 (Microsoft 365 read-only)
- Amended by: ADR 0043 (move to Deleted Items, master categories)

## Context

Christian decided (13.12.2026) that Jeeves marks processed mail in Outlook and drafts
replies, sent only after his approval in the app (F33, F37). Until now the Graph client could
only read.

## Decision

- `GraphClient.write` sends exactly two calls, checked against `WRITE_ALLOW_LIST` before any
  request: `PATCH /users/{mailbox}/messages/{id}` with `categories` only, and
  `POST /users/{mailbox}/messages/{id}/reply` with `comment` only. No send-mail, forward,
  move, delete or read-flag. Writes are never retried. A contract test pins the list.
- Both are offered as built-in tools of the M365 connection (`mark_mail`, `reply_to_mail`) and
  pass the tool gate like any MCP tool: catalogued, blocked until Christian classifies them,
  counted against the daily write limit. Their target argument `mail_urn` is preset, so it
  comes from the task (the mail that started it), never from model output.
- Marking sets `Jeeves` and `Jeeves: <label>` and keeps Christian's own categories.
- A reply goes to the original sender (Graph's reply endpoint takes the recipient from the
  mail) from the mailbox the mail arrived in, with the mailbox's signature appended by code.
  The reply is a category C proposal: Christian reads and may correct the text in the app;
  approving sends it.

## Consequences

- The Entra app needs `Mail.ReadWrite` and `Mail.Send` (application). Restrict it to the
  watched mailboxes with an Exchange application access policy.
- Marking every mail counts as a write: the M365 connection's daily write limit has to fit
  the mail volume (e.g. 200).
- Drafts in Outlook's draft folder and replies to all recipients are not built; they would be
  further allow-list entries with their own decision.
