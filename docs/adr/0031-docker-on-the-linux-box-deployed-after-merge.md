# ADR 0031: Docker on the Linux box, deployed after every merge to main

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0011, ADR 0021

## Context

Jeeves runs on an always-on Linux box (ADR 0011) next to PostgreSQL with pgvector and
Ollama for BGE-M3 embeddings (ADR 0021). KiGis deploys automatically after a merge: GitHub
Actions waits for green CI on `main`, then calls a forced SSH command on the server that
accepts only a git ref and runs a deploy script. KiGis itself runs natively (venv + systemd).

## Decision

- The whole stack runs in Docker Compose (`deploy/compose.yaml`): `db` (pgvector), `ollama`,
  a one-shot `migrate` (migrations, `sync_schedules`, `check --deploy`), `web` (Gunicorn with
  Uvicorn workers, ASGI) and `worker` (`qcluster`). One image for web, worker and migrate.
- The deploy trigger is taken over from KiGis unchanged in shape: `Deploy` workflow after a
  successful CI run of a push to `main`, deploying the tested commit only; manual dispatch
  for rollbacks; SSH key restricted to `jeeves-deploy-ssh`, which accepts a ref and nothing
  else.
- The image is built on the box from the checked-out commit (`deploy/deploy.sh`), tagged with
  the commit. No registry: nothing to authenticate, nothing published. The current and the
  previous image are kept.
- Static files are collected at build time and served by WhiteNoise; TLS is terminated by a
  reverse proxy on the box. `web` is published on loopback only (proxy on the host) and joins
  an external network under the alias `jeeves-web` (proxy in a container, e.g. Nginx Proxy
  Manager).
- Secrets live only in `/etc/jeeves/jeeves.env` on the box (root:jeeves, 0640), used for
  compose substitution and as the containers' environment. Never in the repository or in
  GitHub; GitHub holds only the SSH deploy key and host data.
- CI builds the Dockerfile and validates the compose file, so a broken image fails the PR,
  not the deployment.

## Alternatives

- Native venv + systemd like KiGis: not chosen, because pgvector and Ollama would be host
  packages with their own upgrade path; Compose keeps the box to Docker and git.
- Building in GitHub Actions and pushing to GHCR: not chosen for now; building on the box needs
  no registry credentials and the box is the only consumer.
- Watchtower or polling on the box: not chosen; deployment must follow green CI, not just a
  new commit.

## Consequences

- The deploy user can only start a deployment of a ref; the `jeeves` user is in the `docker`
  group and therefore effectively root on the box.
- A rollback to an older ref does not undo migrations. Migrations stay backward compatible for
  one release, or a rollback needs a database restore.
- A deployment restarts the worker; running jobs are interrupted and recovered by the
  orchestrator (ADR 0026); agents that already wrote are not restarted.
- Database backups are not part of this decision yet.
