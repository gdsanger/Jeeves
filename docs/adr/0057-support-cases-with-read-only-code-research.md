# ADR 0057: Support cases, worked out with context and a read-only code research

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0001 (mixed agent runtime), ADR 0016, ADR 0025, ADR 0042, ADR 0055, ADR 0056

## Context

Support requests, bug reports and feature requests reach Christian by mail, as files or as notes.
Answering them meant a loop through Agira: open an issue, let Agira's coding agent look, wait. For
most requests the answer already exists somewhere (an earlier issue and its solution, Outline, the
code itself). Christian wants Jeeves to work a request out right from the source: assess it, look
for similar issues and their solutions, draft a reply and a first version of an Agira issue that he
refines (alone or with Claude) before anything is created. Where only the code can tell, Jeeves
should be able to look into the repository.

ADR 0025 kept the Agent SDK / Claude Code out as a runtime until there was a sandbox and tool
filtering. Christian decided: the Claude Agent SDK in the Jeeves worker, with the API key (not
his subscription), and the costs are watched.

## Decision

**Two stages, both started by a click, both writing nothing.**

1. **Support case** (`SupportCase`, `jeeves.orchestration.support`). "Support ausarbeiten" on a
   source (a mail on the mail page, an upload, an Outline document via the source page of
   ADR 0056) creates one case per source and queues the skill `support-case`
   (`JEEVES_SUPPORT_SKILL`, Sonnet, no actions). Its context: the source text (runner section
   `<source>`/`<mail>`), `agira_similar`, Jeeves' own context search and the Agira projects. The
   result is assessment (bug, handling question, feature, other), product, summary, related Agira
   items, an answer draft, an issue draft (title; description with "Ausgangslage", "Analyse",
   "Akzeptanzkriterien", "Herkunft"), whether a code research is recommended and the question for
   it. Code applies the result field by field and never over the person's later edit (like
   ADR 0042).
2. **Code research** (`jeeves.agents.code_research`, task kind `research`). "Im Code
   recherchieren" runs one Claude Agent SDK session on a fresh shallow clone of the repository the
   **rules** name (`targets.github_repo`, optionally `github_ref`, for skill `support-case`,
   matched on `result.product`/`result.assessment`). The result (answer, cause, places in the code,
   fix idea, confidence, open questions) is stored on the case; "Ergebnis ins Issue übernehmen"
   appends it to the issue draft (code writes the section, not a model).

**Similar Agira items are found by code.** Agira has no search tool. `agira_similar` reads the
compact item list (`list_items_overview`, open items and items closed in the last 90 days), ranks
titles by shared words with the source and fetches the best three with description and solution
(`get_item`). Both tools must be classified *read*.

**The code research only reads.**
- Tools: `Read`, `Grep`, `Glob`, nothing else (`tools` and `allowed_tools`), with
  `permission_mode="dontAsk"`. A `PreToolUse` hook decides every call: another tool, a path
  outside the checkout or a glob that leaves it is denied.
- Isolation: no settings, hooks, plugins or `CLAUDE.md` loading from the repository
  (`setting_sources=[]`; the agent may read `CLAUDE.md` as a file), a home directory of its own,
  `.git` and symbolic links removed before the session, the folder deleted afterwards.
- GitHub access through a connection of the new kind `github` (slug `JEEVES_GITHUB_CONNECTION`),
  holding a fine-grained token with read access to contents only. The token reaches `git` only
  through its environment (`GIT_CONFIG_*`), never the command line, a URL or a file.
- Targets never come from a model: the repository is a rule target; the question is the person's
  (drafted by the skill, editable).

**Costs stay in the gateway.** `begin_agent_session` checks price and monthly budget before the
session; the session is capped by `max_budget_usd` at the smaller of
`JEEVES_CODE_RESEARCH_COST_LIMIT_EUR` (default 2 €) and the budget left; `settle_agent_session`
books one `AiCall` (kind `agent`) per model from *our* price table and the tokens the SDK reports,
never the SDK's own cost figure. A session that times out or crashes without a usage report is
booked at its cap. The SDK's helper model is set to the session's model, so every token has our
price. The case page shows the costs of analysis and research.

**Nothing leaves Jeeves from the case.** "Issue in Agira vorschlagen" creates a proposal with one
declared action, Agira `create_item`: project and type from the rule, title and description exactly
as the person left them. "Antwort als Entwurf vorschlagen" (mails only) creates a proposal with
`draft_mail` (ADR 0055): mailbox and recipient from the mail itself. Both are category C and wait
for the person's approval like every other write. Jeeves never sends the answer; it lands in
Outlook's drafts.

**Timeouts.** The research job runs with `LLM_TASK_TIMEOUT_MAX`; clone timeout plus session timeout
stay below it (contract test). One session per job. A research interrupted by a restart or a
timeout is never started again automatically (it would cost again); the case shows it as failed.

## Alternatives

- Not Claude Code through Christian's subscription, because Jeeves is an API client (F18) and
  costs must be counted in Jeeves' own ledger.
- Not the research as an agent of ADR 0025 (our own loop), because finding the place in a code base
  needs many file reads; Claude Code's tool loop does that well, and a read-only sandbox (tools,
  hook, isolated folder) is now in place.
- Not a GitHub MCP server or the GitHub search API, because code search there misses context
  across files and is rate-limited; a shallow clone is cheap and exact.
- Not letting the skill create the issue directly as an action, because Christian wants to refine
  the first version before it exists; a proposal from the edited case keeps the approval gate.
- Not a model choosing the Agira project or the repository, because targets come only from rules.

## Consequences

- Setup: `ANTHROPIC_API_KEY` (already set), a connection of kind "GitHub (nur lesend)" with slug
  `github` and a fine-grained read-only token, a rule per product (skill `support-case`, condition
  `result.product eq <Produkt>`, targets `agira_project`, `agira_type`, `github_repo`), Agira tools
  `list_items_overview` and `get_item` classified *read*, `create_item` *write*, `draft_mail` on
  each M365 connection *write*.
- The image gets `git`; the Claude Code CLI comes bundled with `claude-agent-sdk` (about 300 MB).
- A research costs typically some ten cents up to the cap; the cap and the model
  (`JEEVES_CODE_RESEARCH_MODEL`, default Opus 5.5 at medium effort) are settings.
