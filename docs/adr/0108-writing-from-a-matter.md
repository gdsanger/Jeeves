# ADR 0108: Mails and letters are written right on a matter; a mail is sent after approval

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0065, ADR 0074, ADR 0077, ADR 0090, ADR 0104

## Context

On 20.12. Christian missed a direct way to write from a matter ("Vorgang"): a mail to someone,
sent, or a letter as Word. A matter could only answer one of its own mails, and only as an
Outlook draft (`matter-reply-draft`). Everything else went through a detour: a todo, then the
case worker (ADR 0104), which also only leaves a draft.

## Decision

- **A "Schreiben" card on the matter page** with two forms, each started only by a click and
  only through `jeeves.orchestration.matter_writing`. Both runs carry the matter as origin; their
  results show in the matter's timeline. One run per skill and matter at a time.
- **Mail (`matter-mail`)**, writes nothing. The person picks the mailbox (preselected by code
  from the matter's context labels when exactly one mailbox fits) and the recipient: an address
  offered by code (senders of the matter's mails and recipients of Christian's sent mails in
  their threads, own mailboxes left out), another one typed, or "Antwort auf" one mail of the
  matter. The skill reads the matter in `<matter>` (and the answered mail in `<mail>`) and
  returns subject and text. Code (`apply_mail`, task follow-up `matter_mail`) hands the text to
  `outgoing_mail.propose` with origin `matter`: one category C proposal, fixed, never lowered by
  a rule, sent once after approval in the app (`send_mail`, or `reply_to_mail` to the mail's
  sender from the mailbox it arrived in). The body can be edited and files attached before
  approval (ADR 0073, ADR 0098). Mailbox and recipient come from the task's inputs, i.e. the
  person's pick, never from the model. The proposal points to the skill run; when no proposal
  could be made (e.g. `send_mail` not classified), the reason stays on the run and the matter
  shows it.
- **Letter (`matter-letter`)**, writes nothing, like `source-letter` (ADR 0090): sender label
  (`privat`, `perculasoft`, `gds`, preselected from the matter's labels), an optional addressee
  and a hint. The Word file is rendered by code on every click in the sender's brand
  (`office.matter_letter_word`); the download checks that the run belongs to the matter.
- The recommendation on a matter (`matter-advice`) may now point to "Mail oder Brief schreiben".
- Neither skill declares `suggest_for: [matter]`: their inputs need the person's pick, which the
  generic "Was tun?" form cannot carry.

## Alternatives not chosen

- A skill action `send_mail` in `matter-mail`: a rule could lower its category or set a target;
  the chat-mail proposal is fixed at C and already carries editor, attachments and sending.
- An Outlook draft as for the other skills (ADR 0055): Christian asked for sending; the approval
  in the app is the gate, as for "Neue Mail" (ADR 0077).
- Letting the model pick among the offered recipients: it would be the first target chosen by a
  model (ADR 0025, ADR 0104).
- Storing the Word file: deterministic, a stored copy would be a second truth (ADR 0090).

## Consequences

- Migration `jeeves_orchestration 0029` (new task follow-up choice).
- Sending needs `send_mail` (and `reply_to_mail` for answers) classified as write on the
  mailbox's connection, as for "Neue Mail" (ADR 0074).
- Tests: `jeeves.orchestration.test_matter_writing` (targets only from the pick, reply only to a
  mail of the matter, unclear run proposes nothing, letter of another matter refused, skills
  write nothing).
