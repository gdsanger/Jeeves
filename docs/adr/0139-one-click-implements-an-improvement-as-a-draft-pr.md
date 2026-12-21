# ADR 0139 · One click implements an improvement as a draft pull request

- Status: Accepted
- Refines: ADR 0135, ADR 0134

## Context

ADR 0135 started each agent stage (plan, implement, review) through its own approval: a click
prepared it, a second click on the proposal page approved it. The plan and the patch ended as
Actions artifacts that nobody could read in Jeeves; a person had to download the patch, open a
pull request, link it and approve a review. For the first real improvement this meant six
clicks across three pages for one change, and the plan was never seen. Christian: "AI first"
means one decision, then the result as a pull request.

## Decision

**One click, one approval.** The improvement page offers "Umsetzen lassen". The click prepares
the category C approval of the `implement` stage exactly as before and approves it with its own
fingerprint in the same request (`improvement_agents.start`, as ADR 0093 does for resolving a
Sentry issue). The approval stays in the ledger with the person as decider; dispatch happens
once; refusals before sending allow a new click, an ambiguous end does not. A separate `plan`
stage is no longer offered (earlier plan approvals stay visible). A review of a later state of a
linked open pull request is started the same way ("Review starten").

**The workflow publishes.** The implementation run keeps its read-only agent job: Codex plans,
Claude Sonnet implements with only file tools and no token. Then, without any model:

- `publish` (contents, issues, pull requests and actions write) checks out the exact base the
  agent worked on, applies the patch with `git apply`, refuses an empty patch or one touching
  `.github/` or `.git/`, refuses an existing branch, runs `ruff check --fix` and `ruff format`
  (the version pinned in `uv.lock`) on the changed Python files because Claude has no shell to
  do it, commits as `github-actions[bot]` to the new
  branch `jeeves/issue-<n>`, opens a **draft** pull request against `main` ("Closes #n", the
  Claude summary as body), posts the Codex plan as an issue comment and dispatches `ci.yml` on
  the branch (a pull request opened with the workflow token starts no `pull_request` run).
- `auto-review` (read only) reviews that pull request with Codex exactly like a review stage.
- `comment` posts the review on the pull request (and, for the old roles, a plan on the issue or
  a review on its pull request).

If the implementation changes nothing (the issue needs no code), the run does not fail: the
model-free job `no-change` posts Claude's answer and the Codex plan on the issue instead.

Nothing merges, approves or force-pushes. Merging stays with the person.

**Jeeves links the pull request.** During the `jeeves:sync-improvements` schedule, after an
implementation was dispatched, code asks GitHub (read connection, GET `/repos/{repo}/pulls`
with `head=<owner>:jeeves/issue-<n>`) for pull requests of that branch and links those whose
head and base are the same repository. A pull request the person unlinked is never linked again
(read from the audit log). The link is audited as Jeeves acting on behalf of the person.

## Consequences

- One click, then a draft pull request with plan, review and CI; the person reviews and merges.
- Setup: in the repository settings, Actions → General → "Allow GitHub Actions to create and
  approve pull requests" must be on (the workflow never approves). The workflow change only
  takes effect once it is on `main`.
- Commits come from `github-actions[bot]`; the patch cannot change workflows, so the agent can
  never widen its own permissions.
- Not done: automatic merge, automatic re-runs, a new stage table, showing artifact contents in
  Jeeves (the plan and review now live on GitHub where the pull request is).
