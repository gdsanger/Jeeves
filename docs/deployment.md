# Deployment on the Linux box

Jeeves runs as a Docker Compose stack on the always-on Linux box and is updated
automatically after every merge to `main` (ADR 0031). Flow:

1. A PR is merged into `main`; the `CI` workflow runs (tests plus image build).
2. On green CI, the `Deploy` workflow connects to the box over SSH. The key may only run
   `jeeves-deploy-ssh`, which accepts a git ref and nothing else.
3. `deploy/deploy.sh` checks out the ref, builds the image, pulls the embedding model, runs
   the `migrate` one-shot, replaces `web` and `worker` and checks `/anmelden/`.

## Files

| File | Purpose |
|---|---|
| `Dockerfile` | Application image (web, worker, migrate) |
| `deploy/compose.yaml` | Stack: `db`, `ollama`, `migrate`, `web`, `worker` |
| `deploy/deploy.sh` | Deployment on the box (user `jeeves`) |
| `deploy/deploy-ssh.sh` | Forced SSH command for GitHub Actions (user `deploy`) |
| `deploy/jeeves.env.example` | Template for `/etc/jeeves/jeeves.env` |
| `deploy/Caddyfile.example` | Reverse proxy with automatic TLS |
| `.github/workflows/deploy.yml` | Deploy after green CI on `main`, manual rollback |

## One-time setup on the box

Run as root. Assumes Debian/Ubuntu with Docker Engine and the compose plugin installed
(`docker compose version`), plus `git` and `curl`.

```bash
# 1. Users: jeeves runs the stack, deploy is only the SSH entry point.
useradd --system --create-home --home-dir /srv/jeeves --shell /bin/bash jeeves
usermod -aG docker jeeves
useradd --create-home --shell /bin/bash deploy

# 2. Code
sudo -u jeeves git clone https://github.com/gdsanger/Jeeves.git /srv/jeeves/app

# 3. Configuration (secrets only here)
install -d -m 0750 -o root -g jeeves /etc/jeeves
install -m 0640 -o root -g jeeves /srv/jeeves/app/deploy/jeeves.env.example /etc/jeeves/jeeves.env
editor /etc/jeeves/jeeves.env      # fill in secrets, domain, keys

# 4. deploy may start the deploy script as jeeves, nothing else
echo 'deploy ALL=(jeeves) NOPASSWD: /srv/jeeves/app/deploy/deploy.sh' > /etc/sudoers.d/jeeves-deploy
chmod 0440 /etc/sudoers.d/jeeves-deploy && visudo -c

# 5. Forced command for GitHub Actions
install -m 0755 -o root -g root /srv/jeeves/app/deploy/deploy-ssh.sh /usr/local/bin/jeeves-deploy-ssh
ssh-keygen -t ed25519 -N '' -C github-actions-jeeves -f /root/jeeves-deploy-key
install -d -m 0700 -o deploy -g deploy ~deploy/.ssh
echo "command=\"/usr/local/bin/jeeves-deploy-ssh\",restrict $(cat /root/jeeves-deploy-key.pub)" \
  > ~deploy/.ssh/authorized_keys
chown deploy:deploy ~deploy/.ssh/authorized_keys && chmod 0600 ~deploy/.ssh/authorized_keys

# 6. First deployment by hand (builds the image, downloads bge-m3, about 1.2 GB)
sudo -u jeeves /srv/jeeves/app/deploy/deploy.sh main

# 7. Login account for the app
cd /srv/jeeves/app && sudo -u jeeves docker compose -f deploy/compose.yaml \
  --env-file /etc/jeeves/jeeves.env exec web python manage.py createsuperuser
```

The username of the superuser should match `JEEVES_PRINCIPAL_USERNAME`.

## Reverse proxy

The proxy terminates TLS and must set `X-Forwarded-Proto` (both Caddy and Nginx Proxy
Manager do). In `/etc/jeeves/jeeves.env`, the public host name goes into both
`DJANGO_ALLOWED_HOSTS` (keep `localhost`) and `DJANGO_CSRF_TRUSTED_ORIGINS`, e.g.:

```
DJANGO_ALLOWED_HOSTS=jeeves.angerlabs.de,localhost
DJANGO_CSRF_TRUSTED_ORIGINS=https://jeeves.angerlabs.de
```

**Proxy in Docker (Nginx Proxy Manager, Traefik).** A proxy container cannot reach
`127.0.0.1:8010` on the host, and container names such as `jeeves-web-1` are not stable.
`web` therefore also joins an external network, `JEEVES_PROXY_NETWORK`, under the alias
`jeeves-web`:

1. Find the proxy's network: `docker inspect -f '{{json .NetworkSettings.Networks}}' npm`
   (for a compose stack usually `<stack>_default`).
2. Set `JEEVES_PROXY_NETWORK=<that network>` in `/etc/jeeves/jeeves.env` and deploy again
   (`sudo -u jeeves deploy/deploy.sh main`).
3. Proxy host target: scheme `http`, host `jeeves-web`, port `8000`.

With the default (`jeeves-proxy` or unset), `deploy.sh` creates and uses `jeeves-proxy`; a configured network
must already exist (the deployment stops with a clear message otherwise). Alternatively keep the
default and attach the proxy
once with `docker network connect jeeves-proxy npm`; that attachment is lost when the proxy
container is recreated, so the first way is preferred.

**Proxy on the host (Caddy).** See `deploy/Caddyfile.example`; it forwards to
`JEEVES_WEB_BIND` (`127.0.0.1:8010`).

## GitHub settings

Repository → Settings → Secrets and variables → Actions:

| Name | Kind | Value |
|---|---|---|
| `DEPLOY_SSH_KEY` | Secret | Content of `/root/jeeves-deploy-key` (private key); then delete the file on the box |
| `DEPLOY_KNOWN_HOSTS` | Secret | Output of `ssh-keyscan -p <port> <host>` |
| `DEPLOY_HOST` | Secret | Host name or IP of the box, reachable from the internet |
| `DEPLOY_USER` | Secret | `deploy` |
| `DEPLOY_PORT` | Secret | SSH port (optional, default 22) |
| `DEPLOY_URL` | Variable | e.g. `https://jeeves.example.de/anmelden/` (optional reachability check) |

GitHub-hosted runners connect from changing addresses. If the box is not reachable over SSH
from the internet (home network behind NAT), the `Deploy` workflow cannot reach it; a
self-hosted runner on the box would then be the alternative (not set up here).

## Operation

```bash
cd /srv/jeeves/app
alias jc='sudo -u jeeves docker compose -f deploy/compose.yaml --env-file /etc/jeeves/jeeves.env'
jc ps                      # status
jc logs -f web worker      # logs
journalctl -t jeeves-deploy  # deployment history
```

Rollback: Actions → Deploy → Run workflow with a tag or commit SHA, or on the box
`sudo -u jeeves deploy/deploy.sh <sha>`. Migrations are not reversed.

Changes to `/etc/jeeves/jeeves.env` take effect with the next deployment or with
`jc up -d --force-recreate web worker`.

Error reporting (ADR 0039): create a *Django* project in Sentry, put its DSN into
`SENTRY_DSN` in `/etc/jeeves/jeeves.env`, recreate web and worker, then check with
`jc exec web python manage.py sentry_check` (the test error shows up as "Jeeves Sentry check").
Without a DSN Sentry stays off.

Volumes: `pgdata` (database), `ollama` (model), `media` (uploads only without S3). The
database is backed up by the worker every night to S3, encrypted with age (ADR 0044); setup,
manual run and restore test: [`backup.md`](backup.md).
Keep `JEEVES_ENCRYPTION_KEYS` in a password manager: without them stored connection secrets
cannot be decrypted.
