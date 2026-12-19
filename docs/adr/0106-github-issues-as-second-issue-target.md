# ADR 0106: GitHub issues as a second issue target

- Status: Proposed
- Date: 2026-12-19
- Refines: ADR 0018, ADR 0042, ADR 0057, ADR 0086, ADR 0097, ADR 0105

## Context

Since 19.12. issues of Christian's Claude projects live on GitHub instead of in Agira
(ADR 0105). Jeeves could only hand a support case or a todo over to Agira. On 19.12. Christian
chose GitHub as a *second* target: existing Agira projects keep going to Agira, new projects go
to GitHub, decided per product.

## Decision

- **Own connection, own token.** New connection kind `gh_issues` ("GitHub-Issues anlegen"),
  slug from `JEEVES_GITHUB_ISSUES_CONNECTION` (`github-issues`). Its secret is a fine-grained
  token with *Issues: read and write* only. The `github` connection stays read-only for the code
  research and the context sync; no token that can write ever reaches a clone.
- **One connection per owner.** A fine-grained token belongs to one owner (Christian's user or
  an organisation such as GDS-Crypto-SERVICES), so there may be several `gh_issues`
  connections. `config.owners` and `config.repos` say which repositories one serves; the tool
  refuses any other. `connection_for(repo)` picks by code: the one connection that names the
  repository's owner or the repository; the default connection only if it names neither. Two
  that claim it, or none, pick nothing and the proposal is refused. Skills declare this as
  `connection: {from: repo_owner, path: <rule target>}`: the repository comes from a rule, the
  connection follows from it.
- **One built-in tool behind the gate.** `create_issue` (`jeeves.connections.github_issues`)
  takes `repo`, `title`, `body` and nothing else (no labels, assignees, milestones). It is in
  the catalogue like an MCP tool, blocked until a person classifies it as *write*, counts
  against the daily write limit and is never retried. `repo` is preset as target argument, so
  it comes from a rule, never from a model. It returns `repo`, `number` and `url`.
- **Support rules choose the target.** A support rule (ADR 0086) gets `issue_target`; `github`
  sends the case's issue to the rule's `github_repo` (the same repository the code research
  reads), Agira's project and type are then not needed. Without it, or with `agira`, nothing
  changes. The rules page has a field "Issues gehen nach"; when Agira's project list is not
  available, GitHub rules can still be saved.
- **The case follows its GitHub issue** like its Agira issue (ADR 0097): code reads
  `owner/repo#number` and the link from the executed action's output (`SupportCase.github_issue`,
  `github_issue_url`; the link is rebuilt from repo and number unless it points at that issue on
  github.com). Its state (open/closed) comes from the synced context source (ADR 0105), a
  database read; no extra call to GitHub. A case with a GitHub issue offers no second issue.
- **Todos** get the hand-over skill `todo-to-github-issue` (category C, `suggest_for: [todo]`):
  title and text written by the model, the repository from a rule of that skill on
  `result.product` (`targets.github_repo`), kept in the admin like the rules of
  `todo-to-agira-issue`. Without a rule the action does not resolve and nothing is created.

## Not done

- Following a GitHub issue's comments or state changes into the case history; the sync's state
  is enough for now.
- Sentry analyses to GitHub (they become support cases first, ADR 0093, and follow the case's
  rule from there).
- Labels, assignees, closing or commenting on issues.

## Consequences

- Setup: per owner a `gh_issues` connection with its token and `config.owners` (the default
  one may leave it out while it is the only one), "Werkzeuge abgleichen", classify
  `create_issue` as *write*; per product a support rule with "Issues gehen nach: GitHub"; for
  todos a rule of `todo-to-github-issue`.
