# ADR 0110: Christian starts a case himself ("Neuer Fall")

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0101, ADR 0104, ADR 0109

## Context

The case worker so far always starts from something Jeeves already holds: an unclear proposal
about a mail or a file (ADR 0101) or a todo (ADR 0104). Christian wants to hand it a job
directly, from the dashboard, without first creating a mail, an upload or a todo: say what it
should find out or prepare, give files if there are any, pick the context.

## Decision

- **"Neuer Fall"** in the quick actions tile opens a dialog (a native `popover`, no script);
  the same form is on the page `/faelle/`, which also lists the cases he started. Fields: the
  instruction (required, up to 4,000 characters), context labels (optional) and files
  (optional, up to ten).
- **A `CaseBrief` is the case's subject** (`jeeves:case:<id>`): the person's text, a title
  code takes from its first line, the labels and the stored files. Files go the usual upload
  way (`jeeves.storage.service.store`, index job, `upload.received` event with the case's URN),
  as on a matter (ADR 0084); no skill is offered for them, the instruction says what to do.
- **Started only by `jeeves.orchestration.casework.start_brief`**, as a task of origin "user"
  with the brief as origin. The inputs are built by code: `subject_urn` and `case_urn`, `title`,
  `text`, the files as `attachments` (so file skills can take them as `upload_urn`), the labels
  as `contexts`. The text is an instruction to the case worker, never a target; recipients,
  projects and amounts still come from skills and rules.
- **Everything else is the ordinary case** (ADR 0101, 0102, 0109): attempts, stall rule,
  reading steps, web rounds, code research, a proposal for whatever reaches the outside, and
  a case of its own that goes to the person when it ends. The case page shows the instruction,
  the files, the case file and the proposals.
- **Links Christian types into the instruction count as given by him** for the web rounds of
  this case (as in his hint, ADR 0109); in a mail or file case, text of the mail never does.
- No mail target in this first stage: a brief has no recipient pick, so the case worker
  cannot propose a mail and says in its summary what should go to whom.

## Consequences

- A question or a small job no longer needs a detour through a mail or a todo.
- The brief stays as the record of what was asked; it is not a todo and does not show in the
  todo list.
- A recipient pick (as on a todo, ADR 0104) can be added later if Christian wants mails out
  of such cases.
