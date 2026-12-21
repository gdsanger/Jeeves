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
  `handled` flag must be true and present, the level not fatal, the wording fitting the code.
  An unsupported claim becomes an ordinary unclear proposal.
- A supported claim ends the run before any proposal or Agira target. The job
  (`jeeves.orchestration.sentry.apply_no_action`) dismisses the notice of the task's notice URN
  in one transaction under the notice's row lock, with one audit entry by Jeeves on behalf of the
  person. Duplicate delivery dismisses once. Nothing is written to Sentry or Agira.
- A notice that came back (`Notice.data.reopened_at`, set by the poll, kept across polls) cannot
  be dismissed by a task started before; analysis deduplication counts only tasks since then.

## Consequences

The exact structure of a handled login rejection in the deployed Sentry answer is to be
confirmed with a sanitized response; until then the check is deliberately strict and anything
unproven stays visible.
