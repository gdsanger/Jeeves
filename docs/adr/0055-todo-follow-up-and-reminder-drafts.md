# ADR 0055: Follow-up dates and reminder drafts for todos

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0035, ADR 0042, ADR 0043, ADR 0049

## Context

Many todos are ones Christian does himself (qualification recommends "Selbst erledigen") but
cannot finish alone: he waits for someone else. Example: "Sarah: Lehrstelle prüfen". "Do it
yourself" must not mean "forget it": he wants the todo back in view on a day he chooses, and
he wants to ask how things stand without writing the mail from scratch.

Until now Jeeves could only answer the sender of a mail it received (ADR 0043). A reminder has
no mail to answer, so it needs a new kind of write.

## Decision

- **Follow-up date.** `Todo.follow_up_on` ("Wiedervorlage am"), set only by the person: in the
  edit form, with quick buttons on the todo (tomorrow, 3 days, a week, two weeks), or together
  with a reminder. A qualification never sets it. Setting it counts as the person's edit
  (`edited_at`), so a running qualification does not overwrite the todo afterwards.
- **"Heute & morgen"** (ADR 0049) lists an open todo on its follow-up day as well as on its due
  day, once if both fall on the same day. A follow-up whose day has passed stays under today
  ("Wiedervorlage seit …") until the person sets a new day, clears it or closes the todo: a
  follow-up that silently drops off the card would be the forgetting this ADR is about.
- **Reminder draft.** The todo page offers "Erinnerungsmail entwerfen": the person picks one of
  his mailboxes (one per address of an active Microsoft 365 connection) and types the recipient
  (suggestions come from senders of recent mail, by code), optionally a name for the
  salutation, a hint and a follow-up date. That starts the skill `todo-reminder-mail`
  (`JEEVES_TODO_REMINDER_SKILL`, category C, inputs `todo_urn`, `mailbox_urn`, `to`, `to_name`,
  `hint`). The skill writes subject and text only.
- **A new built-in M365 tool `draft_mail`** behind the tool gate: target arguments
  `mailbox_urn` and `to`, so both come from the task's own inputs, never from model output.
  It saves a plain-text mail to exactly one recipient with the mailbox's signature in the
  mailbox's Drafts folder (`POST /users/{mailbox}/messages`). It is blocked until a person
  classifies it, counts against the daily write limit and is never retried.
- **Never sent.** `WRITE_ALLOW_LIST` gets exactly one entry: `POST /users/{id}/messages` with a
  body of `subject`, a `Text` body and one `toRecipients` entry. No Cc, Bcc, attachments or
  other fields; `/send`, `sendMail` and `forward` stay refused (contract tests). Christian sends
  the draft from Outlook himself, so the last look at recipient and text is always his.
- **Connection by mailbox.** `connection: {from: mailbox, path: …}` now also takes a mailbox URN
  (`jeeves:mailbox:<id>`): the action goes to that mailbox's connection, so one skill serves
  every tenant, as with mail URNs.
- Memory and context help the wording (du or Sie, what it is about), never the recipient or
  the mailbox.

Not chosen: sending the reminder after approval (a mail to a new recipient leaves the house;
a draft keeps the last step in Outlook, where Christian sees his thread history); taking the
recipient from memory or context (a target from model output, against the core rules); a
reminder offered as a suggestion on every todo (`suggest_for`, ADR 0027: suggestions run with
inputs built by code, but here the recipient must be typed first); a second "waiting for"
status on the todo (the follow-up date says the same with one field and fits the card).

## Consequences

- Setup per tenant: Entra application permission `Mail.ReadWrite` (already needed for
  categories and moving) covers creating drafts; then "Werkzeuge abgleichen" on each M365
  connection and classify `draft_mail` as a write.
- The proposal in the inbox shows recipient and mailbox; approving it saves the draft, nothing
  more. A rejected proposal writes nothing.
- The follow-up date reaches skills in the todo's `<todo>` section and the MCP tool
  `list_open_todos`.
