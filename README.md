# Jeeves

Personal assistant core ("Layer 2") and app for Christian Angermeier's private projects.
Jeeves reads mail, files, calendars and business applications, lets skills and agents judge
what to do, and turns their results into proposals that a person approves in the app. Code
applies what was approved, at most once, and records it in an append-only audit log.

The app is a Django + HTMX PWA (German UI); Jeeves is also an MCP server for Claude and other
MCP clients. Invariants: [CLAUDE.md](CLAUDE.md). Decisions: [docs/adr/](docs/adr/README.md).
Improvement plan (J01 to J18, one GitHub issue each, e.g.
[J05](https://github.com/gdsanger/Jeeves/issues/118)):
[issues of this repository](https://github.com/gdsanger/Jeeves/issues?q=is%3Aissue+J0).

## What it does today

| Area | Capabilities |
|------|--------------|
| Mail | Several Microsoft 365 mailboxes; the mail butler triages every new mail, marks it in Outlook, proposes replies, forwards, issues, invoices and tasks; follow-ups on sent mail without an answer; mail from the chat or the app after approval |
| Approvals | Every write is a declared action; rules decide the category (A runs by rule, B/C wait for a click); emergency stop |
| Context | Hybrid search (pgvector + keywords) over mail, uploads, Outline, GitHub wiki and issues; global search; context labels; noise kept out |
| Files | Uploads with an instruction; PDFs, Office, spreadsheets, .eml/.msg, images and scans (vision); Word documents and letters in the brand of a context |
| Work | Todos with qualification and hand-over; matters ("Vorgänge") that hold mails, files and todos; support cases with read-only code research; a case worker that works unclear cases to a solution; web research |
| Business applications | Agira, KiGis, MoneyPlan, Sentry, Home Assistant through MCP connections with classified tools (read tools free, write tools behind approval) |
| Dashboard | "Braucht dich", today and tomorrow (calendar, due todos), board tiles for KiGis, Agira and the house, morning briefing, web push, health checks, autonomy and AI costs with a budget |

See the [roadmap](docs/roadmap.md) for completed and upcoming work.

## Architecture in one picture

```
Agira · KiGis · MoneyPlan · Claude · Jeeves app (Layer 1)
                 │  MCP / HTTP
┌────────────────┴──────────────────────────────────────────────┐
│ web | api | mcp_server        no business logic                │
│ orchestration                 events, tasks, schedules, flows  │
│ agents → skills               judge, never write               │
│ rules | approvals | context | memory | documents               │
│ ai | connections | storage    gateway, tool gate, S3           │
│ audit → core                  append-only log, URNs            │
└────────────────┬──────────────────────────────────────────────┘
       PostgreSQL + pgvector · S3 · Ollama (BGE-M3) · django-q2 worker
                 │
Microsoft 365 · Outline · GitHub · Home Assistant · Sentry · Umami · web (Layer 4)
```

Each block may only import blocks below it (checked by `lint-imports`). Details:
[docs/architecture.md](docs/architecture.md).

## A typical day

- **08:00** The morning briefing arrives by mail and on the dashboard: appointments, todos due
  today, open invoices, what waits for a decision.
- **During the day** New mail is triaged in the background. Advertising disappears from the
  context, info mail lands under "Info", requests become proposals: a reply draft, an Agira
  issue, an invoice for KiGis. A push names only that something new waits.
- **A few clicks** Under "Braucht dich" Christian approves, corrects or rejects proposals;
  Outlook drafts are sent from Outlook. An unclear case goes to the case worker or becomes a
  todo.
- **In a chat** Claude searches the context, starts tasks or proposes a mail through the MCP
  server; anything that writes still waits for approval in the app.
- **At night** Backup, context sync, health checks, house and energy readings run as
  schedules in the worker.

## Development

Requirements: Python 3.12 or 3.13 (CI and the image use 3.13), [uv](https://docs.astral.sh/uv/),
PostgreSQL 16+ with the `pgvector` extension.

```bash
uv sync --locked --extra dev --extra prod   # exactly the versions in uv.lock
. .venv/bin/activate
cp .env.example .env                        # adjust DATABASE_URL
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver                  # app; the worker: python manage.py qcluster
```

A database for development, if none is at hand:
`docker run -d -p 5432:5432 -e POSTGRES_USER=jeeves -e POSTGRES_PASSWORD=jeeves pgvector/pgvector:pg16`.

Checks before every commit (the same as CI):

```bash
uv lock --check
ruff format . && ruff check . && lint-imports
python manage.py makemigrations --check --dry-run
python manage.py lint_skills && python manage.py lint_agents
python manage.py test
```

Dependencies are pinned in `uv.lock`; CI and the image install only from it and fail when it
does not match `pyproject.toml`. Adding, updating and rolling back dependencies:
[docs/dependencies.md](docs/dependencies.md).

Inspect the machine-readable product catalogue with `python manage.py list_capabilities`.
See [ADR 0128](docs/adr/0128-capability-catalogue.md) for what the exported status covers.

## Deployment

Docker Compose on the Linux box, deployed automatically after every merge to `main`:
see [docs/deployment.md](docs/deployment.md) and ADR 0031. The image is built on the box from
the same lock CI tested.

## Setup checks

After the first deployment, and whenever something seems off:

1. `docker compose … run --rm migrate` ends without error (migrations, schedules,
   `check --deploy`).
2. `/anmelden/` answers and the login works; *Leitstand* shows no emergency stop.
3. `python manage.py check_health` (or the health tile) reports no error: worker, schedules,
   embeddings, backup, deployment state.
4. *Verbindungen*: every connection is synchronised and its tools are classified; a new or
   changed tool stays blocked until classified.
5. `python manage.py backup_now` stores an encrypted backup ([docs/backup.md](docs/backup.md)).
6. `python manage.py sentry_check` sends a test event, if Sentry is configured.

## Setup of single areas

### Connecting Claude (MCP)

Jeeves serves MCP at `https://<JEEVES_BASE_URL>/mcp`, protected by its own OAuth 2.1 server.
In Claude, add a custom connector with that URL; Claude registers itself and you log in with
your Jeeves account. Approvals, skill drafts and the emergency stop stay in the app (ADR 0033).

### Mail intake

1. In Entra ID, give the Jeeves app the application permissions `Mail.ReadWrite` and
   `Mail.Send` and restrict them to the watched mailboxes with an Exchange application access
   policy (ADR 0035).
2. In the admin, create a connection of kind Microsoft 365 with slug `m365` (config
   `{"tenant_id": "…", "client_id": "…"}`, client secret as secret) and set its daily write
   limit to fit the mail volume (marking counts as a write).
3. On the page "Verbindungen", sync the tools of `m365`, `agira` and `kigis` and classify
   them in the admin (`mark_mail`, `reply_to_mail`, `create_item`, `dokument_hochladen`,
   `eingangsbeleg_erfassen`, `aufgabe_anlegen` as write).
4. Add rules for skill `mail-to-agira-issue` that set the targets `agira_project` and
   `agira_type` (e.g. condition `result.product eq "KiGis"`).
5. Add mailboxes in the admin (address, folder, default contexts, signature). The first sync
   is a baseline; only mail that arrives afterwards is processed. Switch a mailbox off in the
   old system (KiGis, Agira) before enabling it here.

The page "Post" shows what arrived and what the mail butler proposed.

### Web research

1. Get a Brave Search API key (search.brave.com, plan "Search").
2. In the app under *Verbindungen*, create a connection of kind *Websuche (Brave)* with slug
   `web` and the key as secret; optional config `{"country": "DE", "search_lang": "de"}`.
3. Synchronise its tools and classify `web_search` and `fetch_page` as *read*.
4. For "Als Agira-Issue": Agira's `create_item` classified *write*, `list_projects` and
   `list_item_types` *read*.

Researches start under *Recherche* (`/recherchen/`). Background: ADR 0087.

## License

Jeeves is licensed under the **Business Source License 1.1** (see [LICENSE](LICENSE)).
On 2029-01-01 it changes to the Apache License, Version 2.0.

Allowed: internal use, adapting it to your own needs, evaluation and use in customer
projects. Not allowed: offering Jeeves as a SaaS or hosted service, selling, sublicensing or
redistributing it or derived products as a product or service, or competing with the
licensor with Jeeves or a derived product.

ISARtec GmbH has a free, non-exclusive right to operate, use and modify Jeeves for its own
internal purposes (see the additional use grant in [LICENSE](LICENSE)).

For commercial licensing or special use cases, please contact the author.
