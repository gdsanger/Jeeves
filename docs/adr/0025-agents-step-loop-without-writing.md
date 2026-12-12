# ADR 0025: Agents: own step loop, one model call per job, no writing

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0001 (mixed agent runtime), ADR 0022

## Context

An agent pursues a goal over several steps. The concept allows the Claude Agent SDK and Claude Code
as runtimes (F17). The invariants still hold: agents judge, code applies; targets never come from
model output; an agent that has written is never restarted automatically. A long agent run inside a
single django-q job would break the timeout nesting (HTTP timeout x attempts < task timeout < Q retry).

## Decision

- Format like skills: a folder with `AGENT.md` (frontmatter `name`, `description`; body = goal and
  instructions) and `agent.yaml` (`runtime`, `model`, `max_tokens`, `skills`, `triggers.events`,
  `triggers.schedule`, `limits.max_steps`, `limits.cost_limit_eur`, `input_schema`). One linter
  (`jeeves.agents.definition.lint`, `manage.py lint_agents`, CI). An agent is only valid if every
  listed skill passes the skill linter.
- The only runtime for now is `jeeves`: our own loop through the AI gateway. Each decision is one
  structured call: `run_skill` (name plus inputs) or `finish` (`ok`/`unclear` plus summary). The model
  sees the task and the results of earlier steps as data in one user message; no assistant turns are
  replayed.
- An agent never writes. It only chooses which of its allowed skills to run. The skill run creates
  proposals as usual, so rules, approvals and the action executor stay the only way to write.
- Inputs chosen by the agent's model are untrusted for targets: target arguments sourced from
  `input` are read from the task's own inputs (`trusted_inputs`). If the task does not carry the
  target, the action is refused (`target_from_model_output`).
- One job per step and one model call per job: `decide` and `run_step` alternate (phase
  `decide`/`skill`), chained by the orchestrator. Each job fits the timeout nesting.
- Limits: `max_steps` (default 8, max 30) and `cost_limit_eur` (agent calls plus its skill runs),
  checked before every decision. A changed definition (version hash) stops a running agent.
- Any end that is not `ok` (unclear, step or cost limit, error) creates an unclear category C
  proposal, so it reaches a human.
- `has_written` is set as soon as an action of one of the agent's skill runs may have written
  (`ActionExecution` running, ok or error). Such a run is never restarted automatically.

## Alternatives

- Not Agent SDK / Claude Code as the first runtime, because both bring their own tools and loop;
  keeping writes behind declared actions would need a sandbox and tool filtering first. They stay
  possible as further `runtime` values (e.g. for coding agents), each with its own ADR.
- Not one job per agent run, because several model calls in one job break the timeout nesting.

## Consequences

Agent runs are slower to start each step (one queue hop) but survive restarts step by step. Coding
agents with Claude Code come later as a separate runtime.
