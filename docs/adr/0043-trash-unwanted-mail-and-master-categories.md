# ADR 0043: Moving unwanted mail to Deleted Items, and Jeeves' master categories

- Status: Accepted
- Date: 2026-12-13
- Amends: ADR 0035 (allow-listed Microsoft 365 writes)

## Context

The first mails went through the mail butler. Two findings (13.12.2026):

- `mark_mail` reported success, but Outlook showed no category. Graph stores any string in
  `categories`, but Outlook (for Mac and the new Outlook in particular) only shows a category
  that exists in the mailbox's master category list.
- Christian wants advertising newsletters and spam moved to the bin by Jeeves, autonomously
  where his rules say so.

## Decision

- Two more entries on `WRITE_ALLOW_LIST`, each with a check of the body, not only its keys:
  - `POST /users/{mailbox}/messages/{id}/move` with exactly `{"destinationId": "deleteditems"}`.
    Deleted Items only: recoverable, never `permanentDelete`, never another folder.
  - `POST /users/{mailbox}/outlook/masterCategories` with a `displayName` of `Jeeves` or
    `Jeeves: <label>`. Jeeves adds its own categories to the master list before marking and
    never touches Christian's.
- New built-in tool `trash_mail` (target `mail_urn`, preset like the others). It passes the
  tool gate: blocked until classified, counted against the daily write limit, never retried.
  Exchange gives a moved mail a new id; the tool stores it on `MailMessage`.
- New skill `trash-mail`, category C. It double-checks that the mail is unwanted bulk mail and
  answers `unclear` (nothing moved) for invoices, orders, account or security notices and mail
  from people. The mail butler runs it only for `newsletter` and `spam`, after `mark-mail`.
- Autonomy comes only from a rule Christian sets (e.g. skill `trash-mail`, `input.kind` eq
  `newsletter` → category A). Without it every move waits for his approval.

## Consequences

- The Entra app needs `MailboxSettings.ReadWrite` (application) for the master list. Without
  it marking still works but stays invisible in some clients; a warning is logged.
- `trash_mail` has to be classified per M365 connection after "Werkzeuge abgleichen".
