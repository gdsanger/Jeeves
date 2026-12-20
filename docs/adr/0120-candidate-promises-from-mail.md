# ADR 0120: Candidate promises are suggested from mail, only on a click

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0027, ADR 0079, ADR 0116, ADR 0119

## Context

Promises are tracked by hand (ADR 0119). Most of them stand in mails. A model can find them,
but a wrong date, a negation read as a promise or a quoted promise counted twice would turn
into wrong reminders. The pilot has to show how often the model misses or invents a promise
before it runs on more mail.

## Decision

- **Skill `extract-commitments`** (category A, no actions, writes nothing): one mail Christian
  received (`<mail>`) or sent (`<sent_mail>`). It returns direction, responsible party,
  counterparty, what, the exact quote, the time words as written and its uncertainty. It never
  computes a date.
- **Sent mail content:** only `SentMail.excerpt`, the mail's own new text (Graph
  `uniqueBody`) as stored for follow-ups (ADR 0079). Quoted history is not there; the intake
  is not widened for this pilot.
- **Only on a click** ("Zusagen finden" on a mail's source page and on sent mail under
  "Nachfassen"); no `suggest_for`, no automatic run on new mail.
- **Code applies the result** (`jeeves.orchestration.commitment_candidates`): the quote must
  stand in the mail (normalised), the date is resolved by code against the mail's date in
  Europe/Berlin (`commitment_dates`), and a candidate is flagged for review for an ambiguous
  date ("demnächst", "nächste Woche", a weekday written on that weekday), an unclear or third
  party, the model's uncertainty, a quote not found, or a missing counterparty.
- **Once per thread:** the key is the Graph conversation, direction and normalised quote, so a
  promise quoted again in a reply or a mail processed twice adds nothing.
- **Suggestions only.** Nothing reads a candidate for a reminder, a mail, a push or the
  briefing. The person confirms (unchanged), edits and confirms, links it to an existing
  commitment, or dismisses it; only confirm and edit create a confirmed `Commitment`. Every
  outcome is audited.
- **Measured like J07:** acceptance = unchanged ÷ (unchanged + edited + dismissed), shown on
  the "Zusagen" page; links are counted apart. `manage.py commitment_pilot <labels.json>`
  compares the stored candidates with a hand-labelled set and lists missed and incorrect
  suggestions. A German pilot set (`jeeves/orchestration/pilot/commitments_de.json`: "bis
  Freitag", "demnächst", a negation, a forwarded promise, a repeated quote) runs in the tests.

## Consequences

- Before the extraction runs on more mail (automatically or on all sent mail), a report of
  missed and incorrect suggestions on real, hand-labelled mail is the gate.
- A model error costs a click, not a wrong reminder: the worst case is a suggestion the person
  dismisses.
