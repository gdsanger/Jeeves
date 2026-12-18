# ADR 0104: The case worker works a todo to its end; a mail goes only to the recipient the person picks

- Status: Proposed
- Date: 2026-12-18
- Refines: ADR 0042, ADR 0055, ADR 0101, ADR 0103

## Context

On 18.12. a todo came out of a staff conversation (ADR 0103): "SharePointer: Doku und
Wiki-Eintrag erstellen, Amadeus informieren". Documentation and wiki entry already existed;
what was left was the mail to Amadeus. Christian wanted to hand the todo to the case worker
like an incoming case: check what is done, judge, and end with a proposal for the mail. The
case worker (ADR 0101) only started on unclear proposals about a mail or a file. Besides, a
mail to a new recipient needs a recipient no model may choose (ADR 0025, ADR 0055).

## Decision

- **A todo can be the case.** "Bis zur Lösung bearbeiten" on an open todo starts the agent
  `case-worker` (`jeeves.orchestration.casework.start_todo`), only by a click, never by itself,
  one run at a time per todo. Inputs are built by code: the todo (`todo_urn`, title, raw text,
  product), its open matter (`matter_urn`, its context labels) and the person's hint. No
  unclear proposal exists, so nothing is folded at the end.
- **The recipient is the person's pick.** The click form offers recipients found by code:
  capitalised words of the todo (title, text, description) that are part of a known
  correspondent's address or name, from received mail (sender) and sent mail (recipient,
  name); own mailboxes are left out. The person picks one, types another address or picks
  "keine Mail", and picks the mailbox. Only the picked `to`/`to_name`/`mailbox_urn` enter the
  task's inputs; they are the only targets a mail of the case can have, read through
  `trusted_inputs` as for every agent (ADR 0025).
- **Skill `todo-mail` ("Mail zur Aufgabe entwerfen")**, category C: writes the mail the todo
  calls for (inform, report a result, ask), from the case worker's hint; after approval it is an
  Outlook draft (`draft_mail`, ADR 0055), never sent by Jeeves. The case worker may also use
  `todo-to-agira-issue`.
- **The case worker checks before it proposes**: what the todo asks for and already exists in
  the context (an Outline page, an issue, a mail) counts as done and is named in the finding.
  Without a picked recipient it does not try a mail; it ends "partial" and says whom the mail
  should go to.
- The todo page shows the case file (shared partial with the proposal page) and the case's
  proposals. The case worker never closes a todo; the person ticks it off.

## Alternatives not chosen

- Letting the model choose the recipient among the code-found candidates: it would be the
  first target chosen by a model; the person's pick on the click form costs one click.
- Sending after approval (`send_mail` like the chat mail, ADR 0074): skills keep producing
  drafts; Christian sends from Outlook.
- Starting the case worker by itself for every new todo: most todos are Christian's own work;
  it would cost attempts without a case.

## Consequences

- A todo that only needs a check and a mail is one click plus one approval.
- Name matching is broad on purpose (German nouns are capitalised too); it only fills the
  offer, the person decides.
