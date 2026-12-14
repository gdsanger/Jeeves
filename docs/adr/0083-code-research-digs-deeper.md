# ADR 0083: The code research digs deeper and reports hypotheses, steps and a workaround

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0057 (read-only code research), ADR 0078 (support area)

## Context

The first real research (support case 1: a Django migration `crm.0008_lead_quelle_fk` fails with
PostgreSQL's "pending trigger events" on `crm_leadquelle`) gave Christian a thin answer. Three
things in ADR 0057's setup pushed the agent towards stopping early:
- the instructions said "stay within the question; stop when you can answer it" and gave no
  method, so the agent answered after the first plausible file;
- effort was medium and the session had 40 turns;
- the result had room for one cause, a list of places and a one-line fix idea, nothing for
  competing hypotheses with evidence, concrete steps or what the affected installation can do now.
The clone had depth 1 and no history, so "since the update" questions had nothing to go on.

## Decision

- **A method in the instructions** (`code_research.INSTRUCTIONS`): anchor on every concrete clue
  of the case (error text, migration, model, table names) by grep, follow the whole chain
  (for a migration: the migration, its dependencies, other migrations on the same tables,
  RunPython/RunSQL, atomic data-plus-schema migrations, deferred constraints, triggers, signals;
  for an app error: URL, view, form, service, model, signals), explain the framework or database
  behaviour behind the message, then hypotheses with evidence (file:lines) and a likelihood. A
  shallow answer is called a failed research.
- **A richer result**, validated as before: `hypotheses` (hypothesis, evidence, likelihood),
  `fix_steps`, `workaround` (what the affected installation can do now) and `verification`,
  besides answer, cause, places, fix idea, confidence and open questions. The case page shows
  them; "Ergebnis ins Issue übernehmen" writes them into the issue draft; the number of turns is
  shown.
- **More room**: effort `high`, 80 turns. The cost cap stays at 2 € per session (setting
  `JEEVES_CODE_RESEARCH_COST_LIMIT_EUR`), still bounded by the monthly budget.
- **Some history**: the clone keeps the last 30 commits (`JEEVES_CODE_RESEARCH_HISTORY_DEPTH`);
  code writes `git log --stat` to a plain file in the checkout (`.jeeves-recent-commits.txt`)
  before `.git` is removed. The agent still has no git and no shell. The `git log` step has its
  own timeout inside the nesting rule (contract test).
- The prompt names the repository and ref; the support skill writes a self-contained question
  (all error texts and names verbatim, environment, what the answer should deliver).

The research stays read-only: same tools (Read, Grep, Glob), same guard, same isolation.

## Alternatives

- Not giving the agent a shell to run `git log` or the test suite, because the research must not
  execute repository code; the history is prepared by code instead.
- Not a full clone, because the history beyond a few weeks rarely helps a support question and
  costs time on large repositories.
- Not raising the cost cap, because 80 turns at high effort with prompt caching fit into 2 € in
  the typical case; the cap remains a setting if it is hit.
- Not a second, follow-up session that criticises the first one, because one deeper session is
  cheaper and the person can already ask for a new research with a sharper question.

## Consequences

- A research costs more and takes longer than before (minutes, typically well below the cap).
- An answer that hits the turn or cost cap still fails without a result; the page says which.
