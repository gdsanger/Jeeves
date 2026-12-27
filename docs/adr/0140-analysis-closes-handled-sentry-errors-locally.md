# ADR 0140: The Sentry analysis closes handled user errors locally as "nothing to do"

- Status: Accepted
- Date: 2026-12-21
- Refines: ADR 0040, ADR 0041

## Context

A handled user error (a rejected login) reached Christian as an unclear proposal, although
nothing is to be done. No capability triaged and closed such events.

## Decision

- The entry point stays "Analysieren" on the notice; the poll still only discovers notices.
- `sentry-to-agira` may answer `disposition: no_action` with a bounded `reason_code`
  (`invalid_credentials`). Code checks the claim against the structured `get_issue_details`
  answer the prompt was built from (`jeeves.skills.sources.no_action_supported`): every
  exception of the event, a chained cause too, must itself be marked handled and carry wording
  that fits the code in its own type or message. Wording elsewhere in the answer (related
  issues, commits, tags) proves nothing; nothing in it may be unhandled or fatal.
  An unsupported claim becomes an ordinary unclear proposal.
- A supported claim ends the run before any proposal or Agira target. The job
  (`jeeves.orchestration.sentry.apply_no_action`) dismisses the notice of the task's notice URN
  in one transaction under the notice's row lock, with one audit entry by Jeeves on behalf of the
  person. Duplicate delivery dismisses once. Nothing is written to Sentry or Agira.
- A notice that came back (`Notice.data.reopened_at`, set by the poll, kept across polls) cannot
  be dismissed by a task started before; analysis deduplication counts only tasks since then.
  The same holds for proposals: once an issue came back, only an open proposal, or one analysed
  or decided since then, keeps its notice hidden.
- The dismissal and the finished task are stored in one transaction, so a worker that dies in
  between leaves neither and recovery cannot analyse a closed case again. The poll locks each
  notice it updates, so it never writes back a dismissal it has not seen.

## Consequences

The check reads `event.exceptions[].mechanism.handled`, the shape in the output schema of
Sentry's public MCP server; a sanitized answer of the deployed server is still to be compared.
An answer in another shape, or an event without exceptions, stays visible. The answer describes
one event, so different events grouped in one issue are recognised only if it carries their
`handled` distribution. A login rejected for a wrong service password looks the same as a user's
typing error; there only the skill's judgement helps.

## Changes

- 2026-12-27: handled status and wording must come from the same exception, reopened issues
  are no longer hidden by an old decision, dismissal and task end together, the poll locks
  (review findings on PR 179).
