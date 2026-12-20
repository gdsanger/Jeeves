# ADR 0123: Meetings are prepared from linked sources, notes become follow-ups by a click

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0049, ADR 0065, ADR 0074, ADR 0103, ADR 0113, ADR 0119
- Issue: #129 (J14)

## Context

Before a meeting, what matters is scattered: mails with the people, open promises, open
todos and support cases of the matter, what was decided last time. After it, decisions, tasks
and promises from the notes have to be entered by hand in three places. Appointments reach
Jeeves only as a snapshot without bodies or attendees (ADR 0049), and that must stay so.

## Decision

- **A meeting is the person's link.** `jeeves.orchestration.meetings` is the only place that
  turns an appointment of the snapshot into a `Meeting`: by a click, with a matter and/or
  contacts the person types. Title and times are copied (and refreshed while the appointment
  is still in the snapshot); participants and bodies are never read and nothing is inferred.
  A private appointment without a link offers no preparation and shows no contacts. Contact
  suggestions are left out until a contact model exists (J16).
- **Preparation is read from local rows only:** the matter's mails and files, mails from and
  sent to the contacts' addresses (90 days), open promises of the matter or naming a contact,
  open todos and support cases of the matter, decisions kept at earlier meetings on the same
  matter or with the same contacts. Every entry has its date and a link; entries older than
  30 days are marked; the calendar's freshness (ADR 0113) is shown. A page view calls nothing
  remote.
- **Notes are drafted by code, not by a model.** Lines marked "Entscheidung:", "Aufgabe:",
  "Zusage:" (mine) or "Erwartet:" (theirs) become draft points; "@Name"/"an Name" and
  "bis dd.mm." fill who and when. A transcript (.vtt, .docx) is stored the usual way and read
  by `jeeves.context.transcripts`. Each point has a key from its kind and normalised text,
  unique per meeting: saving the notes again keeps taken and dismissed points, removes only
  drafts whose line is gone and creates nothing twice.
- **Follow-ups go through the existing services, only by a click, each point once:** a task
  through `todos.capture` (attached to the matter), a promise through `commitments.create`
  (source the meeting), a decision is kept on the meeting. The follow-up mail is built by code
  from the taken points; the person edits it, picks a recipient from the meeting's contact
  addresses and the mailbox, and it leaves only as a category C proposal of `outgoing_mail`
  (origin `meeting`) through the normal approval.

## Alternatives considered

- Not reading attendees from the appointment to prefill contacts, because ADR 0049 keeps
  attendees out and a private appointment must not leak who was there.
- Not a model that extracts points in the background: markers cost nothing, are predictable
  and keep the person's words. If a model draft is added later, it runs only on a click
  through `jeeves.ai.gateway` with the strict budget reservation (ADR 0114) and still only
  drafts points; the matter skill "Gespräch auswerten" (ADR 0103) stays for long transcripts.
- Not a second promise or task store on the meeting: a taken point only records the URN of
  what the existing service created.

## Consequences

- One new page per meeting (`/termine/<id>/`) and a list (`/termine/`); "Vorbereiten" on each
  appointment under "Heute & morgen".
- Contacts are free text until J16; only addresses find mails.
