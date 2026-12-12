# Deployment on the Linux box

Jeeves runs as a Docker Compose stack on the always-on Linux box and is updated
automatically after every merge to `main` (ADR 0029). Flow:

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

Reverse proxy: see `deploy/Caddyfile.example` (Caddy obtains the certificate itself). Any
proxy works if it forwards to `JEEVES_WEB_BIND` and sets `X-Forwarded-Proto`.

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

Volumes: `pgdata` (database), `ollama` (model), `media` (uploads only without S3). A database
backup is not set up yet; until then, `jc exec -T db pg_dump -U jeeves jeeves > backup.sql`.
Keep `JEEVES_ENCRYPTION_KEYS` in a password manager: without them stored connection secrets
cannot be decrypted.
