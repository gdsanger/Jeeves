# ADR 0119: Promises are tracked by hand first

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0042, ADR 0065, ADR 0079, ADR 0080

## Context

Christian promises things in mails and meetings ("schicke ich Ihnen bis Freitag") and waits
for promises of others. Todos cover his own next step and the follow-up of sent mail covers
one kind of waiting, but neither says who owes what to whom, and an answer to a mail is not
the promised thing. Before any model suggests promises (J11), the model and the workflow are
settled by hand.

## Decision

- **`Commitment`** (`jeeves.orchestration.commitments`, the only writer): direction ("Von mir
  zugesagt" / "Warte auf andere"), what, counterparty, optional due date, original source by
  URN, linked matter, status (unconfirmed, confirmed, done, cancelled). Entered by the person
  on the "Zusagen" page or on a matter; confirmed at once unless left unconfirmed.
- **History:** confirm, reschedule, complete, cancel, reopen and edit each write a
  `CommitmentEvent` (person, old and new status and date, note) and an audit entry.
- **Christian's next step stays a `Todo`:** "Als Aufgabe" captures one (once) through
  `todos.capture` and links it; the todo keeps its own life.
- **Sent-mail follow-ups are linked, not duplicated:** a promise linked to a `SentMail` that is
  still followed up (ADR 0079) is left out of the briefing; Jeeves already reminds of the mail.
  When the follow-up ends, the promise is due like any other.
- **Only the person fulfils a promise.** A reply in the thread closes the follow-up, never the
  promise; no code path besides the person's click marks it done.
- **Briefing:** confirmed promises due today or overdue, each once, on the day they are due
  (moved date = new day). Undated or unconfirmed promises appear only in the review list on
  the "Zusagen" page.

## Consequences

- No model and no reminder mail: the briefing and the lists are the reminder. Suggestions from
  mail (J11) feed this model only through the person's confirmation.
- A matter shows its promises; the promise is not a matter item, so matter rules (thread,
  sender, topic) never touch it.
