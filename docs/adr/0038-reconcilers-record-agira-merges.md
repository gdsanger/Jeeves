# ADR 0038: Reconcilers: Jeeves records merges in Agira's Agent Queue

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0022, ADR 0023, ADR 0026, ADR 0036

## Context

When GitHub's webhook does not reach Agira, a merged PR stays in "Merge fehlt" and Christian
checks GitHub by hand and clicks "Merge nachtragen". That is routine work Jeeves can do on its
own. Jeeves has no GitHub connection; Agira has one and already refuses to record a merge that
GitHub does not confirm.

## Decision

- Agira offers `check_agent_queue_merges` (read: GitHub's state of every "Merge fehlt" PR) and
  `record_agent_queue_merge(job_id)` (write: the "Merge nachtragen" logic, which asks GitHub
  again and records nothing unless the PR is merged). No GitHub connection in Jeeves
  (Christian, 2026-12-13).
- `jeeves.orchestration.reconcile`, schedule `jeeves:agira-merges` every 15 minutes, no model:
  it runs only if the check is classified read **and** the action write. For each job GitHub
  reports as merged it accepts one event (`agira-queue`/`merged:<job_id>`, idempotent) and
  creates one proposal (skill name `agira-record-merge`) with one declared action. The job id
  comes from Agira's answer, never from a model.
- Rules decide the category (default A). Category A is approved by rule unless the emergency
  stop is on; any other category or a paused Jeeves leaves the proposal for Christian. Audit,
  `ActionExecution`, the daily write limit and "never retried" apply as for every action.
- Jeeves never merges a PR; there is no tool for it.

Not chosen: a GitHub connection in Jeeves (a second token for something Agira already does);
writing straight from the job without a proposal (would bypass rules, emergency stop and the
execution ledger); retrying a failed record (the "Merge fehlt" notice stays, Christian sees it).

## Consequences

- After deploying Agira: "Werkzeuge abgleichen" on `agira`, classify `check_agent_queue_merges`
  as read and `record_agent_queue_merge` as write.
- A rule with skill `agira-record-merge` and category C turns the autonomy off again.
