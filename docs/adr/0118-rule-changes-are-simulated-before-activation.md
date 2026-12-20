# ADR 0118: Rule changes can be simulated on stored runs before they are activated

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0023, ADR 0086, ADR 0116

## Context

Whether a new rule makes a skill automatic (category A) or sends its proposals to another
target is today learned only after it is active, on live mail. The engine read its rules
from the database, so there was no way to evaluate a rule set that is not active.

## Decision

- **Two entry points in `jeeves.rules.engine`:** `evaluate(rules, facts, default_category)`
  applies an explicit, ordered rule set and reads nothing from the database;
  `active_rules(skill)` loads the enabled rules in their order; `decide()` is `evaluate` over
  `active_rules`. The engine contract tests run against both.
- **Simulation** (`jeeves.orchestration.rule_simulation`, page "Leitstand → Regeländerung
  simulieren"): for one skill and 7, 30 or 90 days, `Facts` are rebuilt from stored skill runs
  (ok and unclear; error runs never reached the rules). The active rules and a candidate (a
  JSON list of rules, validated like stored ones and never saved) are evaluated on identical
  facts.
- **Missing facts skip a case**, never guess it: a referenced `input.*` path that the stored
  run lacks (except for `exists`), or an ok run without a result. Skipped cases are counted
  with the missing fact; coverage is comparable ÷ all cases.
- **Report:** category changes with transitions, target changes, newly automatic cases
  (highlighted), and conflicts: a newly automatic case whose recorded decision (ADR 0116) was
  an edit or a rejection. Up to 10 sample cases plus every conflict.
- **Bound preview:** a `RuleSimulation` stores the candidate, a hash of it and a hash of the
  active rules. Once the active rules change, the preview is stale and its diff is hidden until
  computed again; an edited candidate is a new preview.
- **Activation stays separate.** The simulation calls no provider and no business tool, creates
  no proposal and changes no rule. Rules are still written in the admin or through support
  rules (ADR 0086).

## Consequences

- Contexts come from the stored run, which may already hold contexts a rule added; a condition
  on `context` can look different from live. The page says so.
- A candidate is the whole new rule set for the skill, `*` rules included: leaving a rule out
  of the candidate simulates removing it.
