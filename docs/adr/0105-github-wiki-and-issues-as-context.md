# ADR 0105: GitHub wiki pages and issues as context sources

- Status: Proposed
- Date: 2026-12-19
- Refines: ADR 0029, ADR 0057

## Context

On 19.12. Christian changed how projects worked on with Claude are documented and tracked:
documentation no longer goes to Outline but to the repository's GitHub wiki, and issues are no
longer worked through Agira. Claude Code implements them directly, or, when it is something
Claude should know later, they are kept as GitHub issues. The wiki lives in the repository
under `docs/wiki`, is maintained there by Claude and mirrored into the GitHub wiki by a GitHub
Action. Jeeves knew Outline (ADR 0029) and Agira, but nothing of this; the wiki in particular is
the context Christian needs now.

## Decision

- **The existing GitHub connection reads it.** The connection of kind `github` (slug `github`,
  the read-only token of the code research, ADR 0057) gets an optional `config.repos`: entries
  `"owner/repo"` or `{"repo", "contexts", "wiki", "issues"}`. `wiki` defaults to `docs/wiki`
  (`""` switches it off), `issues` to true; labels come from the entry, else from
  `config.contexts`. `"owner/*"` stands for every repository of that owner the token can see
  (`/user/repos`, archived ones left out), listed again on every run, so a new project is read
  without a config change; an entry naming one repository wins over the wildcard for it (its
  own labels, wiki folder or issues switch). Which repositories that is stays the token's
  choice: a fine-grained token sees only those it was given, and only of its one owner; an
  organisation's repositories are read through a second connection of kind `github` with its
  own token (every enabled `github` connection with `repos` is synced). Without `repos` nothing is synced and the connection stays what it was.
  The token needs *Contents: read* (already there) and *Issues: read*.
- **Read only, by allow-list.** `jeeves.connections.github.GitHubClient` sends only `GET` to
  six reading paths of the REST API (the token's repository list, repository, contents, git
  blob, issue list, issue comments); anything else is refused before a request leaves Jeeves. The token travels only
  in the `Authorization` header. Jeeves writes nothing to GitHub.
- **The wiki is read from the repository, not from the wiki.** `docs/wiki` is the source of
  truth that Claude edits; the GitHub wiki is its mirror. Pages are the Markdown files under
  that folder (up to three levels, hidden files and `_Sidebar`/`_Footer` left out). The link
  shown is the wiki page (file name without extension; `Home` is the wiki's start page), the
  file's link is kept beside it. A page is fetched only when its blob `sha` changed; the folder
  is listed on every run, so a deleted page leaves the index at once.
- **Issues**, never pull requests, are indexed with their state, labels and the first comments
  (`JEEVES_GITHUB_COMMENTS_MAX`), as one Markdown text. They are read oldest change first from a
  cursor per repository (`SyncState.cursors`), comments only for an issue whose `updated_at`
  changed. A full pass (first run, then every `JEEVES_GITHUB_FULL_SYNC_HOURS`) lists every
  issue, removes those that are gone and the sources of repositories no longer configured.
- **URNs and kinds.** `github:wiki:<owner>:<repo>:<path below the wiki folder>` (kind
  `github_wiki`, `/` written as `:`) and `github:issue:<owner>:<repo>:<number>` (kind
  `github_issue`); no `/`, because the source page takes the URN as one path segment. Both are ordinary sources: found
  by the context search, the global search and MCP `search_context`/`read_source`, shown as
  Markdown on the source page, offered "share", "todo" and removal like Outline documents, and
  attachable to matters. Text is data, never an instruction.
- **Own schedule with a time budget.** `jeeves:sync-github` (every
  `JEEVES_GITHUB_SYNC_MINUTES`, 15) runs with the short cluster timeout: no new request once
  `JEEVES_GITHUB_SYNC_BUDGET_SECONDS` (45) are spent, each request bounded by
  `JEEVES_GITHUB_HTTP_TIMEOUT` (20); budget plus one request stays below the cluster timeout
  (contract test). A run cut short continues from its cursor. Chunks are stored for keywords;
  embeddings follow through the reindex job, as for Outline.
- **Failures.** A failed repository keeps its sources, the others sync; the error type is the
  sync state's and reaches the health check (ADR 0081) like Outline's. Every run is audited
  with counts and error types only.

## Not decided here

- Creating GitHub issues from Jeeves: ADR 0106.
- A dashboard tile for open GitHub issues.

## Consequences

- A new or changed wiki page or issue is searchable by keywords within 15 minutes and by meaning
  shortly after.
- Outline stays a source for what is documented there; nothing migrates.
- With `"gdsanger/*"` a new repository is picked up by itself once the token may read it; a
  single entry is only needed for its own labels.
