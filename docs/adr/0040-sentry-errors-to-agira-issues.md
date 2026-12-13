# ADR 0040: Sentry errors become Agira issues through an analysis skill

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0018, ADR 0022, ADR 0027, ADR 0028, ADR 0032, ADR 0036

## Context

Christian's applications report errors to Sentry (Jeeves itself since ADR 0039). He wants to pick
up an error in Jeeves, have it analysed with what Jeeves knows (Outline, open Agira items) and
push it to Agira as an issue, where Agira's Agent Queue implements the fix. Sentry offers a
hosted MCP server (`https://mcp.sentry.dev/mcp`, OAuth) with `search_issues` (Sentry search
syntax, default `is:unresolved`) and `get_issue_details` (stack trace, tags, suspect commit,
Seer analysis).

## Decision

- **Connection** `sentry` (MCP) to Sentry's hosted server, login through Jeeves' OAuth client
  (ADR 0032; discovery, dynamic client registration, PKCE). The organization-scoped URL
  `https://mcp.sentry.dev/mcp/<org>` is recommended; `config.organization` is the alternative.
- **Watch** `sentry` in `jeeves.orchestration.notices`: `search_issues` (classified *read*) every
  5 minutes with `is:unresolved`, last 14 days, 25 newest; `config.sentry_query`,
  `config.sentry_period` and `config.project` adjust it. Each issue becomes a notice under
  "Braucht dich"; a resolved issue disappears with the next successful poll. The parser keeps
  short id, project, culprit and link in `Notice.data` (code-built, never model output). Field
  names are read defensively because Sentry's server has renamed them before.
- **Pick-up is a click**, never automatic: "Analysieren und als Issue vorschlagen" on a Sentry
  notice starts one task for the skill `sentry-to-agira` (`jeeves.orchestration.sentry`). Its
  inputs come from `Notice.data`. One analysis per Sentry short id: a second click starts
  nothing unless the first run failed or was cancelled.
- **Context sources** are a new, declared part of a skill (`context_sources` in `jeeves.yaml`,
  `jeeves.skills.sources`): code gathers material before the model call, each source in its own
  section, all of it data. Three exist:
  - `sentry_issue`: `get_issue_details` (classified *read*), shortened to 12,000 characters;
  - `search`: hits from Jeeves' context index for title and culprit (`jeeves.context`);
  - `agira_open_items`: Agira's `list_open_items` (classified *read*) for the project the rules
    choose for this run, so the model can name a likely duplicate.
  A source that is not configured or fails says so in its section; the run goes on.
- **The skill** `sentry-to-agira` (category C, Sonnet, cost limit 0.30 €) writes title and a
  German description with "Fehler", "Analyse" (hypothesis with confidence), "Lösungsvorschlag",
  "Mögliche Dubletten" and "Herkunft". Its one action is Agira's `create_item`; `project_id` and
  `type_id` come from a rule on `input.sentry_project`, never from the model. Without a rule the
  proposal is unclear and nothing is created. Christian approves in the inbox; Agira's queue
  takes it from there.

Not chosen:
- Analysing every new Sentry issue automatically: an error storm would cost tokens for issues
  nobody wants filed. The click is the filter; autonomy can follow once it proves itself.
- A link back from Sentry to the Agira item (`link_issue`/`add_issue_note`): it would be a
  second write per proposal and a further tool to classify; dedup lives in Jeeves (one analysis
  per short id) and the Agira description carries the Sentry link.
- Writing the fix idea into Agira's `solution_description`: Agira's review treats it as the
  expected solution, but here it is a hypothesis. It stays in the description, marked as such.
- An agent with tool access: the steps are fixed (read details, search, list items, write), so
  code gathers and one model call judges (ADR 0022).

## Consequences

- Setup: connection `sentry`, kind MCP, `config.url` = `https://mcp.sentry.dev/mcp/<org>`, log
  in, "Werkzeuge abgleichen", classify `search_issues` and `get_issue_details` as read (all write
  tools stay blocked). On `agira`, classify `list_open_items` as read. One rule per Sentry
  project: skill `sentry-to-agira`, condition `input.sentry_project eq <slug>`, targets
  `agira_project` and `agira_type`.
- The audit log and `ToolInvocation` record the read calls like any other.
- Further context sources are one builder in `jeeves.skills.sources` plus the linter's list.
