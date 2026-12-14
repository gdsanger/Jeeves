# ADR 0066: Requests become Jeeves todos, not KiGis tasks; the triage keeps newsletters to advertising

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0034, ADR 0042, ADR 0062
- Number: 0065 is taken by the open matters PR (#59).

## Context

The degree of autonomy (ADR 0045) showed 13 of 44 mail butler cases in 30 days as unclear.
Reading the runs gave three causes:

- **Eight mails were sorted as `newsletter` although they were account, compliance or platform
  notices** (a marketplace asking for tax data for e-invoicing, a supplier asking to confirm
  e-invoicing data by a deadline, a developer platform announcing obligations, a weekly security
  report) **or network notifications** (LinkedIn, XING). `trash-mail` rightly refused to bin
  them, which made the whole case unclear.
- **Two mails without a fitting kind**: the daily overview of Christian's own KiGis, and a reply
  to a meeting invitation without text. `mark-mail` then answered `unclear` itself instead of
  picking its label `unclear`.
- **A request was handed to KiGis as a task** (`mail-to-kigis-task`) although there was no
  concrete task in it. Christian replaces KiGis tasks with Jeeves todos (ADR 0042); a request
  from another company belongs to a topic in Jeeves, not to Perculasoft's ERP.

## Decision

- **`newsletter` means advertising only.** Account, contract, tax, compliance and platform
  notices from a provider Christian uses, security and monitoring reports, network
  notifications, automatic mails from his own applications and replies to meeting invitations
  are `info`, even when sent to many. A mail without text is sorted by sender and subject when
  they say enough.
- **`mark-mail`'s label `unclear` is a normal `ok` answer**, so the mail is marked.
- **The mail butler proposes no routing step for `support`.** It still drafts a reply if a
  person waits. The request is listed under "Info" (`jeeves.orchestration.info`) with a tag
  "Anfrage"; its suggested step is the hint, so "Aufgabe anlegen?" is one click away. Christian
  decides there whether it becomes a todo, another skill ("Anders einordnen", which still offers
  `mail-to-kigis-task`) or nothing. Info stays outside "Braucht dich".
- **`forward-mail` writes a short neutral note when Christian gives no hint** instead of ending
  unclear; he sees the Outlook draft before anything leaves.

## Alternatives not chosen

- Not a rule that makes `trash-mail` autonomous for more kinds, because the refusals were right:
  the mails mattered; the error was the triage's kind.
- Not a fact per sender ("Amazon Business is info"), because the pattern is general; facts stay
  for Christian's corrections of single cases (ADR 0060).
- Not a new skill that proposes a todo from a mail, because a todo is captured only by the
  person (ADR 0042, ADR 0062); the Info list already offers that click.
- Not "Braucht dich" for requests, because the reply draft already waits there when a person
  waits for an answer; a second entry would count the same mail twice.
- Not assigning requests to a matter now, because matters are still open (PR #59); once merged,
  the Info list can offer "zu Vorgang" as a further follow-up.
