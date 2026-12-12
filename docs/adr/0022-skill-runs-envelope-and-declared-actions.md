# ADR 0022: Skill runs, result envelope and declared actions

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0009, ADR 0013

## Context

Skills judge, code applies. The format (ADR 0009) needs a concrete run contract.

## Decision

- `jeeves.yaml` holds `category`, `model` (provider, model, effort), `max_tokens`, optional `cost_limit_eur`, `input_schema`, `result_schema` and `actions`. One linter (`jeeves.skills.definition.lint`) checks it everywhere: loader, `manage.py lint_skills`, CI, later the MCP tools.
- A run validates inputs first (no model call if invalid), then asks for a fixed envelope via structured output: `status`, `result`, `confidence`, `reasoning`, `title`. Inputs are passed as data inside `<input>`, never as instructions.
- The parser never raises; anything it cannot read becomes `unclear` and lands in the inbox as an unclear proposal without actions.
- Actions name connection, tool and argument sources: `input`, `result`, `rule` or a fixed `value`. A tool argument classified as target (ADR 0018) must not come from `result`; such a run ends as an error and goes to a person.
- With actions, a run creates a proposal. Category A is approved by rule and executed at once.

## Consequences

`cost_limit_eur` is stored and linted; it is enforced once agents make several calls per run (K3). A skill run makes exactly one model call.
