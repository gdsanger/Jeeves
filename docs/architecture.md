# Architecture

Jeeves is Layer 2 of a four-layer setup:

1. Business applications (Agira, KiGis, MoneyPlan, ...), Claude Desktop, the Jeeves app
2. **Jeeves** (this repository)
3. Context (pgvector index, Outline)
4. External services (Microsoft 365, Home Assistant, MCP servers, Sentry)

## Building blocks

| Django app | Role |
|------------|------|
| `jeeves.web` | App: dashboard, chat, inbox, control room, studio (Django + HTMX PWA) |
| `jeeves.api` | REST API for the app (`/api/v1/`) |
| `jeeves.mcp_server` | Jeeves as MCP server for Claude Desktop, incl. tools to build skills |
| `jeeves.orchestration` | Events, tasks, schedules; state machine; resume after restart |
| `jeeves.agents` | Agent definitions and runs (Agent SDK / Claude Code) |
| `jeeves.skills` | Skill definitions, linter, skill runner |
| `jeeves.rules` | Rules as data, contexts, personas, mailbox profiles |
| `jeeves.approvals` | Proposals awaiting approval, corrections, expiry |
| `jeeves.context` | Retrieval: vector search, relations, live lookups |
| `jeeves.memory` | Working memory, facts and preferences, experience |
| `jeeves.documents` | Brands per context, document model, Markdown/HTML converters, Word renderer incl. letters (ADR 0089, ADR 0090) |
| `jeeves.ai` | Gateway to language models, cost booking |
| `jeeves.connections` | Microsoft 365, MCP client, Home Assistant, GitHub; tool catalogue |
| `jeeves.storage` | Uploads, object storage (shared S3 of KiGis) |
| `jeeves.audit` | Append-only audit log |
| `jeeves.core` | URNs, base helpers |

The order of the table is the dependency direction: a block may use blocks
below it, never above. Checked by `lint-imports`.

## Data stores

| Store | Content | Location |
|-------|---------|----------|
| Definitions | Skills (`skills/`), agents (`agents/`), prompt fragments | Files in this repository |
| Configuration | Contexts, personas, rules, tool classification | PostgreSQL |
| Operations | Tasks, events, runs, approvals, suggestions | PostgreSQL |
| Audit log | Who did what, when | PostgreSQL, append-only |
| Context index | Chunks, BGE-M3 embeddings, entities, relations | PostgreSQL + pgvector |
| Memory | Facts, preferences, experience | PostgreSQL |
| Files | Uploads and generated files | S3 (shared with KiGis) |
| Foreign data | Issues, invoices, bookings, mails | Stay in their systems; Jeeves keeps URNs |

## Build order

- **K0** Scaffolding, PostgreSQL + pgvector, audit log, ADRs (done)
- **K1** Connections: AI gateway, Microsoft 365 (read), MCP client (ADR 0016-0019, done)
- **K2** Skills, runs, rules, approvals (ADR 0022-0023); inbox, studio raw view, upload with
  instruction (ADR 0024) (done)
- **K3** Agents and orchestration (ADR 0025-0026), control room with emergency stop, dashboard,
  quick actions and AI-first upload with three suggestions (ADR 0027)
- **K4** Context: index with hybrid search and file text for skills (ADR 0028); Outline as
  first source (ADR 0029); memory with confirmed facts and experience (ADR 0030)
- **Before K5** OAuth client for MCP connections and connection page (ADR 0032); Jeeves MCP
  server with OAuth and skill drafts (ADR 0033)
- **K5** First real flow: central mail intake with the mail butler (ADR 0034); Outlook
  categories and replies after approval as the only writes to Microsoft 365 (ADR 0035)
