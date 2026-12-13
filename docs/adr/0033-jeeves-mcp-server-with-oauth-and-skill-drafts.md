# ADR 0033: Jeeves MCP server with OAuth and skill drafts

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0005, ADR 0015 (M3: skills are built by AI through the Jeeves MCP server)

## Context

Claude Desktop and Claude Code should talk to Jeeves: search its context, write skills, start
work and read its state. Approvals, rules and the emergency stop must stay in the app.

## Decision

- Jeeves serves MCP over streamable HTTP at `/mcp` in the same process as Django; `config.asgi`
  routes `/mcp` and the protected resource metadata to the MCP app (stateless, JSON responses,
  DNS rebinding protection with the allowed hosts and Claude's origins).
- Jeeves is its own OAuth 2.1 authorization server (django-oauth-toolkit): authorization code
  with PKCE, refresh token rotation with reuse protection, resource indicator, dynamic client
  registration only for allow-listed redirect URIs (Claude). Login to authorize is the normal
  Jeeves login. Tokens must carry scope `jeeves`, the audience `/mcp` and an active user; the
  token's user is the principal of every tool call.
- Tools (no business logic, services only): `search_context`, `read_source`, `list_skills`,
  `get_skill`, `lint_skill`, `save_skill_draft`, `list_agents`, `start_task`, `get_task`,
  `list_open_proposals`, `list_facts`. There is deliberately no tool to approve or reject,
  accept drafts, change rules, classify tools or switch the emergency stop (contract test).
- Skill drafts: `save_skill_draft` stores a `SkillDraft` with its lint result; nothing takes
  effect. A person accepts it in the Studio; then the files are written to
  `JEEVES_LOCAL_SKILLS_DIR` (on the media volume in the container, so it survives deploys).
  Repository skills always win, cannot be drafted and are changed through git.
- `start_task` creates a user task through the orchestrator; a run only produces proposals.
- Errors come back as tool errors with a hint; unexpected exceptions are logged and never
  leak internals.

## Consequences

- Claude can create and refine skills end to end, while every activation, approval and rule
  change still passes Christian in the app.
- `JEEVES_BASE_URL` must be the public https URL; it is the OAuth issuer and MCP resource.
