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
