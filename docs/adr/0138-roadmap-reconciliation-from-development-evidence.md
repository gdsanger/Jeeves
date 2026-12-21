# 0138 · Roadmap reconciliation from development evidence

Status: Accepted

## Context

J28 keeps the repository roadmap current from what J24 (issue), J25 (pull requests) and J27
(rollout) already know. Priorities, scope and completion must stay with the maintainer.

## Decision

- The owner maps an approved improvement to a roadmap ID (`J` and two digits) on its detail
  page (`ImprovementProposal.roadmap_id`, unique per owner when not blank, revision-checked,
  cleared by reopening, audited as metadata). Only these explicit mappings count; a title never
  matches.
- `jeeves.orchestration.roadmap_sync` reads `docs/roadmap.md` on `main` of the improvement
  repository through `GitHubClient.file_text` (GET only, 256 KiB decoded cap, streamed response
  cap, UTF-8, exact path) on a click. No model, no worker, nothing is written to GitHub.
- It changes only one marker-delimited evidence table after the J28 brief. Rows are static
  labels and validated same-repository issue, PR and commit links, and only for IDs that occur
  exactly once in the backlog table, with a verified J24 issue in the improvement repository and
  healthy J25 tracking. An unreadable cached read keeps the published row. The Done column is
  never touched; a merge or deployment is an observation, not completion.
- The preview is bound to user, source bytes, rows and patch bytes. A download recomputes
  everything and refuses a stale preview; otherwise it returns the reviewed bytes as
  `roadmap.patch` for the normal pull request process.

## Consequences

A manually broken table or marker pair makes the preview fail with a recoverable message
instead of guessing. A published deployment observation is not retracted merely because a later
rollout has not been compared yet.
