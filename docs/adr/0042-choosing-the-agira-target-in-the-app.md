# ADR 0042: Choosing the Agira target in the app when no rule matches

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0022, ADR 0023, ADR 0040, ADR 0041

## Context

A Sentry error of a project without a rule (ADR 0040) ends as an unclear proposal: the analysis
is there, but the action "create the Agira issue" cannot be resolved because no rule provides
`agira_project`. Christian then had to leave the proposal, write a rule in the admin and analyse
again. The decision he actually makes is simple: which Agira project (and type) this belongs to.

## Decision

- An open Sentry proposal whose run ended with `missing_rule_target` shows "Agira-Issue
  anlegen": a choice of Agira project (from Agira's `list_projects`, classified *read*; a number
  field if it is not) and item type (suggested from an existing rule of the skill).
- Submitting it resolves the run's declared actions again with exactly these targets
  (`jeeves.skills.runner.resolve_with_targets`), creates a new **pending** proposal (category C)
  and closes the unclear one. The person then approves it as usual; the approval fingerprint
  covers the resolved targets.
- "Als Regel für Sentry-Projekt … merken" (ticked by default) stores a rule
  (`input.sentry_project eq <slug>` → `agira_project`, `agira_type`), validated like every
  rule, so the next error of that project is targeted by rules.
- A target still never comes from model output: it comes from rules, inputs, fixed values or,
  now, a person's choice in the app.

Not chosen: approving in the same click, because the person should see the resolved action
before it runs; letting the model suggest the project, because targets must not depend on model
output (CLAUDE.md); a generic target form for every skill, because the project list is Agira's
and the first case is Sentry. `mail-to-agira-issue` can reuse the same pieces later.

## Consequences

- Classify Agira's `list_projects` as read for the project list.
- Audit: `rules.rule_created` when a rule is remembered.
