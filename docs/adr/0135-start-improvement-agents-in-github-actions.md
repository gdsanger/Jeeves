# ADR 0135 · Start improvement agents in GitHub Actions, one approval per stage

- Status: Proposed
- Refines: ADR 0018, ADR 0133, ADR 0134

A published improvement (J24 issue) is implemented by agents that run in GitHub Actions, not in
Jeeves. Jeeves only starts them, and only after a person approved that stage. Three roles:
`plan` (Codex Sol High), `implement` (Claude Sonnet 5.5) and `review` (Codex Sol High). Their
plan, patch and review are artifacts of the workflow run; nothing commits or merges on its own.

**One approval per stage.** The improvement page offers each stage as a category C approval
that code prepares on a click. Plan and implementation belong to the improvement
(`improvement-agent-plan`, `improvement-agent-implement`, run `jeeves:improvement:<pk>`); a
review belongs to one open pull request of the J25 tracking (`improvement-agent-review`, run
`jeeves:improvement:<pk>:pull:<n>`). The approvals ledger is the lineage, there is no new table.
Preparation locks the improvement row. A stage is dispatched once: pending, sending, confirmed
and uncertain stages cannot be prepared again. A refusal before anything was sent (tool not
classified, daily limit) allows a fresh approval, as in ADR 0133. A re-run of a stage that
GitHub confirmed is deliberately not offered.

**What leaves Jeeves.** The tool `dispatch_agent` of the new connection kind `gh_actions` posts
`{"ref": "main", "inputs": {"role", "issue", "pull"}}` to
`/repos/{repo}/actions/workflows/jeeves-agent.yml/dispatches` (REST version 2026-03-10). Workflow
and ref are fixed in code. `repo`, `role`, `issue` and `pull` are target arguments; the
repository is taken from the verified J24 issue and must equal both
`JEEVES_IMPROVEMENT_GITHUB_REPO` and the connection's `config.repo`. `pull` is 0 for plan and
implementation, and for a review an open pull request linked in J25. Title, brief and case
material are not sent; the workflow loads the issue itself with its read-only token.

**Result.** GitHub answers 200 with a numeric `workflow_run_id`. Only a positive integer is a
run; the Actions link is built from repository and id. Any other answer, a timeout or a missing
id is an ambiguous end: shown as uncertain with a pointer to the repository's Actions, never
retried.

**Setup.** Create a fine-grained token for the one repository with *Actions: read and write*.
Use an account with repository write access so the Codex action's actor check passes.
Add a connection of kind "GitHub-Agent auslösen" with that token as secret and
`{"repo": "owner/name"}` as configuration, then sync its tools and classify `dispatch_agent`
as *write*. It is separate from the read-only `github` and the `gh_issues` connections.
Set `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` in GitHub Actions for the workflow
`.github/workflows/jeeves-agent.yml`. The file must be on the repository's default branch
and on `main`.

**Workflow.** GitHub Actions reads the issue with a repository token that has read permissions.
An implementation run first creates its own plan with Codex Sol High, then passes that plan and
the issue to Claude Sonnet 5.5. A review run reads the diff of the associated open PR targeting
`main`, checks that the head and base stayed stable during export, and checks out the exact base
for source context. It records both SHAs. The workflow uploads the plan, patch or review as
an Actions artifact for seven days. A maintainer can apply the patch, open a pull request and
associate it in J25 before requesting a review.

Approvals for these stages cannot be corrected or reproposed through the generic views; the
preview shows repository, role, issue and pull request with their links.
