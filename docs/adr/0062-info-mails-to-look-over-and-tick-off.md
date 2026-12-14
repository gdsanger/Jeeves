# ADR 0062: Mails sorted as information are listed to look over and tick off

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0034, ADR 0042, ADR 0060

## Context

The mail butler routes issues, invoices and requests; a mail the triage sorts as `info` gets no
routing step, only its Outlook label (`mark-mail`, category A, executed by rule). Its proposal is
done at once and disappears from view. Some information still asks Christian to act: an EHEIM
filter reported air in its pump chamber; the butler said so in its summary ("Handlungsbedarf
besteht zwar praktisch"), but nothing offered a next step. A todo for every such mail would be
too much, and "Braucht dich" is for cases an agent cannot finish without the person.

## Decision

- **An "Info" card on the dashboard and a page `/info/`** (`jeeves.orchestration.info`) list the
  mails of the last `JEEVES_INFO_DAYS` days (default 14) whose latest successful triage says
  `info`. The list is read from the triage runs; nothing is copied. A mail a person already
  handled another way ("Falsch eingeordnet?", ADR 0060) drops out.
- **Info is not "Braucht dich".** It never counts towards the core's "needs" or the "Braucht dich"
  card; it is a list to look over.
- **Ticking off is the only state:** `InfoAcknowledgement` (one per person and mail) records
  "zur Kenntnis genommen" or a follow-up (todo, other skill) with what it started. "Zurückholen"
  deletes the row; a follow-up that ran stays. "Alle zur Kenntnis genommen" ticks off the list.
- **Follow-ups are the person's clicks, through the existing single entry points:**
  - "Aufgabe anlegen" captures a todo through `todos.capture`, with a text code prefills from
    the hint and the mail (subject, sender, URN) and the person may edit. Qualification and
    hand-overs (e.g. to Agira) follow as for every todo (ADR 0042).
  - "Anders einordnen" runs `reclassify.reclassify` on the mail's `mark-mail` proposal: Agira
    issue, KiGis task, reply draft, upload skills per attachment, with normal approval, relabel
    and the optional fact (ADR 0060).
- **A possible need for action is a hint, never a todo.** The triage returns `action_hint`: for
  `info` only, one sentence on what Christian should do himself, empty otherwise. The list puts
  items with a hint first, marks them "Möglicher Handlungsbedarf" and offers "Aufgabe anlegen?".
  The butler names the hint in its summary. No code and no model creates a todo by itself.

## Alternatives not chosen

- Not a new triage kind ("info with action"), because the routing steps and the Outlook label
  stay the same; a field keeps old runs readable (missing means no hint).
- Not an automatic todo for every hint, because Christian finds that too much; the hint plus one
  click keeps the decision with him.
- Not "Braucht dich", because info items do not block anything and would bury the agent cases.
- Not a copy of the mail into its own model at triage time, because the triage run already holds
  everything; a hook in the agent loop would be a second place that decides what is info.
- Not acknowledging in Outlook (read flag, category), because the list is Jeeves' own view; the
  Outlook label stays `mark-mail`'s job.
