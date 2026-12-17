# ADR 0101: A case worker works unclear cases to a solution (stage S0)

- Status: Proposed
- Date: 2026-12-17
- Refines: ADR 0025, ADR 0051, ADR 0075

## Context

A mail or file that a skill or the mail butler judges once and finds unclear stays where it is
until Christian looks at it. The judgement follows a fixed script: one triage, one routing step.
Nobody checks a suspicion (is this phishing? which product does this bug report belong to?),
and nothing records what was tried. On 17.12. Christian described an agent that keeps working
on such a case: it forms suspicions, chooses its own means (search, read, skills), tests them,
and documents what led to the goal and what did not. Approval only for what has an effect
outside Jeeves, and when it finds no satisfying solution. A limit in attempts rather than euros.
The full concept with stages S0 to S4 is in Outline ("Konzept: Fälle agentisch bis zur Lösung
bearbeiten (Fallbearbeiter)"); Christian confirmed it on 18.12. and ordered S0.

## Decision

- **The existing agent loop, extended** (ADR 0025), not a long Agent SDK session: one model call
  per job, one step per job, targets only from the task's inputs. An agent opts in with
  `case_file: true` in `agent.yaml`; the repository's `case-worker` is the only one so far.
- **Case file on the run.** `AgentRun.hypotheses` (at most six, each with key, statement,
  status `open | confirmed | rejected`, confidence and a history entry whenever status or
  confidence change, with the evidence) and `AgentRun.outcome` (`solved | partial | gave_up`).
  Each step carries `kind` (`search | read | skill`), the model's `finding` about it and whether
  it was `useful`. Code merges and caps what the model proposes; a step that failed or was
  skipped never counts as useful. JSON fields on the run rather than a separate model: the case
  file belongs to exactly one run and is only ever read with it.
- **Freedom to examine.** Besides the agent's skills, a case worker may `search_context` (code
  calls `jeeves.context.search`, five hits, text cut) and `read_source` (one source by URN
  through `jeeves.context.text_for`, cut at `JEEVES_CASE_READ_MAX_CHARS`). Both only read; they
  are steps like a skill and count as attempts. No tools of business applications directly
  (that is S2), no web (ADR 0087 stays), no code research yet.
- **Discipline to write.** Writes stay skill proposals with the usual rules and approval: the
  case worker never writes. A case that ends "solved" without any proposal of its steps still
  creates a category C proposal, so a person closes it (ADR 0051).
- **Limits by code.** Attempts per case `JEEVES_CASE_MAX_ATTEMPTS` (default 8, clamped 5 to
  10). Two judged steps in a row without a finding stop the case as `stalled`. A step identical
  to an earlier one is recorded as `skipped` and not run. The cost limit of the agent
  (5 € per case) and the monthly budget remain the hidden emergency anchor. Every stop ends as
  `gave_up` with a C proposal.
- **Start.** `jeeves.orchestration.casework` is the only place that starts a case worker:
  - by a click on "Bis zur Lösung bearbeiten" in "Wie weiter?" of an open unclear proposal
    about a mail or a file, with an optional hint; and
  - by itself after a skill or agent task ended with an unclear proposal
    (`JEEVES_CASE_AUTOSTART`, default on), as an autonomous task: held while paused.
  Never for the case worker's own proposals, never twice for one proposal, never for Sentry
  analyses (ADR 0040 stays: a person's click starts those). Inputs are built by code from the
  proposal, its mail or upload and the run that left it.
- **The origin closes into the case.** When the case worker ends, the unclear proposal it
  started from is folded (ADR 0051) into the proposal that now carries the case: its own, else
  its latest step proposal. Folding, not dismissing: the person still closes the case.
- **Shown in the app.** The proposal page shows the case file ("Fallakte") on the case
  worker's proposals, its step proposals and the proposal it started from: state and reason of
  the stop, attempts used, cost, suspicions with their course, each attempt with its finding.

## Consequences

- Unclear cases are worked on without a click, at the cost of up to eight model calls each.
  Christian sees why the case ended where it ended.
- Not in S0: a question to the customer that continues the case (S1), direct read tools of
  business applications and mail headers for phishing checks (S2), patterns learned from
  earlier cases (S3), distilling frequent cases into cheaper skills (S4).
- An agent without `case_file` behaves as before.
