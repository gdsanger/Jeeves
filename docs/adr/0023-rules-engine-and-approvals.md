# ADR 0023: Rules engine and approvals

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0012, ADR 0013

## Context

Category and targets must be deterministic and testable; approvals must not act on outdated proposals.

## Decision

Rules:
- A rule is data validated against a JSON schema before it is stored: skill (or `*`), priority, conditions (`input.*`, `result.*`, `context`, `status`, `confidence` with `eq`, `ne`, `in`, `not_in`, `contains`, `lt`, `gt`, `exists`; all must match) and an effect (`category`, `targets`, `contexts`).
- Among matching rules the most restrictive category wins; without one, the skill's category applies. A run that is not `ok` is always C. Rules may lower a category (e.g. to A for a well-known case); that is the purpose of rules as data.
- Targets come from rule effects (first by priority wins), never from model output. Conditions may read model output.

Approvals:
- A proposal stores the resolved actions and a fingerprint over category and actions. Approving requires the fingerprint the person saw; a correction changes it, so an outdated view cannot approve.
- Proposals expire after `JEEVES_PROPOSAL_TTL_DAYS` (7).
- Execution is at most once per action (unique constraint on proposal and index), in order, stopping at the first failure; the rest is marked skipped.
- Approving happens only in the app; the MCP server and API never approve (contract test).

## Consequences

Retrying a failed action means a new proposal, decided again by a person.
