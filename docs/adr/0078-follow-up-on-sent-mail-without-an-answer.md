# ADR 0078: Sent mail without an answer is followed up, by code, with one approved reminder

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0019, ADR 0034, ADR 0035, ADR 0049, ADR 0055, ADR 0073, ADR 0074

## Context

Christian writes a mail that asks for something, waits, and forgets to ask again. Todos have a
follow-up date and a reminder skill (ADR 0055), but only for a todo he captured himself; most
waiting happens in plain mail. Jeeves reads the inboxes (ADR 0034), so it sees answers. It does
not see what was sent, and a mail sent from Outlook never passes through Jeeves.

## Decision

- **Sent Items are read** per watched address (`Mailbox.watch_sent`, on by default; one mailbox
  row per connection and address, as for senders). Delta query with the same baseline as the
  inbox: only mail sent from now on. Headers (`SentMail`: one To recipient, sent time, Graph
  conversation) plus the mail's own new text (`uniqueBody`, without the quoted thread), cut at
  4,000 characters. Mail Jeeves sent lands there too and is treated alike.
- **Code decides whether a mail waits for an answer**, never a model
  (`jeeves.orchestration.follow_ups.expectation`): a question mark (links removed) or a
  request phrase ("Rückmeldung", "Bescheid", "let me know" …) in the own text, exactly one To
  recipient, not one of Christian's own addresses. Everything else is kept as "keine Antwort
  erwartet"; the person can switch it on ("Doch nachfassen") or off ("Nicht nötig") and move
  the date. A model call per sent mail was rejected: most mails never need a reminder, and
  the reminder skill can still answer `unclear` for a mail that does not wait.
- **An answer ends the wait**: a mail arriving in the same thread (same connection, same Graph
  conversation, later than the sent mail) from someone else, recorded when the inbox is
  polled. Automatic replies (out of office, undeliverable) do not count. A later mail Christian
  sends in the same thread supersedes the earlier one; the newest mail of a thread is the one
  that waits, and carries the number of reminders sent so far.
- **Due date**: sent day plus `JEEVES_FOLLOW_UP_DAYS` (default 5), a Saturday or Sunday moved to
  the Monday. From then on the mail stands under "Heute & morgen" (overdue under today) and on
  "Post › Nachfassen".
- **One reminder per due date, drafted by a skill, sent after approval.** An hourly schedule
  (`jeeves:follow-ups`, origin *schedule*, held by the emergency stop) queues
  `JEEVES_FOLLOW_UP_SKILL` (`follow-up-mail`, category C) for each due mail. Its one action,
  the built-in tool `send_follow_up`, replies in the thread of the sent mail to its one
  recipient, with the mailbox's signature; the body can be edited as HTML before approval
  (ADR 0073). Mailbox, sent mail and recipient are task inputs built by code from `SentMail`,
  target arguments of the tool, and the tool checks the recipient against the stored mail.
  Moving the date allows a new draft; "Erinnerung jetzt entwerfen" drafts before the date.
- **Late approval sends nothing**: if an answer arrives while the reminder waits, the proposal
  expires (`approvals.expired`, reason recorded), and the tool refuses for any mail that no
  longer waits.
- **The Graph allow-list grows by one write**: `POST /users/{u}/messages/{id}/reply` with
  `comment` and `message.toRecipients` of exactly one recipient, nothing else (no Cc, no body,
  no file). A plain reply to a sent mail would go to Christian himself.

## Consequences

- After the deploy: "Werkzeuge abrufen" on each Microsoft 365 connection and classify
  `send_follow_up` as *write*; until then a due reminder is drafted but cannot be approved
  into a send. The app registration's `Mail.ReadWrite` already covers Sent Items.
- `watch_sent` can be switched off per mailbox in the admin (e.g. a shared mailbox).
- Mails to several To recipients are not followed up; a reminder to one of them would be a
  guess. Cc is never addressed.
- The daily write limit of the connection counts each reminder.
- Rejected: drafting only on click (the point is that Jeeves comes back by itself); a reminder
  as a new mail (it would leave the thread); detecting answers by subject (unreliable, the
  conversation id is what Exchange threads by).
