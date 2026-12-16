# Jeeves

Personal assistant core ("Layer 2") and app for Christian Angermeier's private projects.
Skills, agents, context, rules and connections, plus orchestration, approvals and an
append-only audit log. The app is a Django + HTMX PWA.

Status: K0 scaffolding. See [docs/architecture.md](docs/architecture.md),
[docs/adr/](docs/adr/README.md) and [CLAUDE.md](CLAUDE.md).

## Development

Requirements: Python 3.12+, PostgreSQL 16+ with the `pgvector` extension.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # adjust DATABASE_URL
python manage.py migrate
python manage.py test
```

Checks before every commit:

```bash
ruff format . && ruff check . && lint-imports
python manage.py makemigrations --check --dry-run
python manage.py test
```

Background worker: `python manage.py qcluster`.

## Deployment

Docker Compose on the Linux box, deployed automatically after every merge to `main`:
see [docs/deployment.md](docs/deployment.md) and ADR 0031.

## Connecting Claude (MCP)

Jeeves serves MCP at `https://<JEEVES_BASE_URL>/mcp`, protected by its own OAuth 2.1 server.
In Claude, add a custom connector with that URL; Claude registers itself and you log in with
your Jeeves account. Approvals, skill drafts and the emergency stop stay in the app (ADR 0033).

## Mail intake (K5)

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

## Web research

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
