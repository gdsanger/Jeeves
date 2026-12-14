# ADR 0080: The morning briefing is built by code and mailed to Christian without approval

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0018, ADR 0035, ADR 0046, ADR 0049, ADR 0055, ADR 0074

## Context

The dashboard already shows what the day holds: appointments and todos under "Heute & morgen"
(ADR 0049, ADR 0055), "Braucht dich", the Info list (ADR 0062), the KiGis and Agira boards
(ADR 0046, ADR 0053) and the systems panel. Christian has to open the app to see any of it.
In the morning he wants one short overview that reaches him by itself, on the phone as well.

Until now Jeeves sends nothing without approval: a reply to a sender and a chat mail go out only
after a click in the app (ADR 0035, ADR 0074).

## Decision

- **Built by code, no model.** `jeeves.orchestration.briefing` puts together today's
  appointments, todos due or up for follow-up, "Braucht dich" (open proposals and notices),
  proposals whose approval ends today, unread info mail, the KiGis and Agira boards and what is
  wrong with Jeeves itself (failed AI call or connection, mailbox sync error, backup failed,
  stale or not set up, AI costs at 80 % of the budget). It reads the snapshots the other jobs
  keep; it calls no model and no business application, so it costs nothing and never waits
  for a host. The headline is a sentence built by code from the counts.
- **Once a day, stored.** Schedule `jeeves:briefing` (`JEEVES_BRIEFING_CRON`, default weekdays
  at 8 in Europe/Berlin) stores one `Briefing` per person and day: titles, counts and app paths,
  never mail bodies or the todos' raw text. A second run on the same day does nothing.
  "Neu zusammenstellen" in the app rebuilds the content, never mails again; on a day without a
  briefing (weekend) the page builds one on click.
- **In the app.** An unread briefing of today is the first card of the dashboard, until
  "Gelesen" or opening `/briefing/`. Earlier briefings are listed there. The PWA has a shortcut
  to `/briefing/`.
- **Mail to Christian himself, without approval: the one exception.** Christian decided on
  14.12. that the briefing comes as a mail without a click. It is bounded by code:
  - mailbox (`JEEVES_BRIEFING_MAILBOX`) and recipient (`JEEVES_BRIEFING_MAIL_TO`, default the
    same mailbox) come from settings only, never from a model or a request;
  - the recipient must be the address of one of Jeeves' own mailboxes, otherwise nothing is sent
    (`recipient_not_own`), so the mail can only reach Christian;
  - plain text only (no code-built HTML; HTML stays a person's edit, ADR 0073), with the
    mailbox's signature;
  - it goes through the tool gate with the existing built-in tool `send_mail` (classified
    *write*, daily write limit, audit), at most once per day (a claim on the row), and a failed
    mail is never retried;
  - while the emergency stop is on, no mail goes out; the briefing stays in the app and says so.
- **Not triaged.** The mail lands in a watched inbox. The intake recognises it by sender and the
  stored subject (`Briefing.mail_from`, `mail_subject`, last three days) and does not record it,
  so the mail butler spends no model call on Jeeves' own briefing.

## Consequences

- After the deploy: set `JEEVES_BRIEFING_MAILBOX` (e.g. the private mailbox) in
  `/etc/jeeves/jeeves.env`; `send_mail` must be classified *write* on that connection (done for
  ADR 0074). Without the setting the briefing is only in the app.
- The briefing is as current as the snapshots: appointments every 5 minutes, notices every
  5 minutes, boards as their watches poll.
- One more write per day counts against the connection's daily write limit.
- Rejected: a model-written summary (costs every day, varies with the model's mood, and the
  facts are already structured); the mail as a proposal approved each morning (a briefing that
  needs a click first is no briefing); HTML mail built by code (would bypass the rule that only a
  person writes HTML); web push to the PWA (needs a push service and keys, and iOS support is
  limited; can follow later without changing the briefing itself); a free recipient (the
  exception would then reach anyone).
