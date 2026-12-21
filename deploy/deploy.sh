#!/usr/bin/env bash
# Deployment on the Linux box (run as user "jeeves", member of the docker group):
#   deploy/deploy.sh [git-ref]      default: main
# Called by deploy-ssh.sh (GitHub Actions) or by hand. See docs/deployment.md.
set -euo pipefail

APP_DIR="${JEEVES_APP_DIR:-/srv/jeeves/app}"
ENV_FILE="${JEEVES_ENV_FILE:-/etc/jeeves/jeeves.env}"
REF="${1:-main}"
cd "$APP_DIR"

# Same folder as the Compose mount (deploy/compose.yaml): the shell variable wins over the env
# file, as it does for Compose. Only this one key is read; the env file is never printed.
STATE_DIR="${JEEVES_PULL_STATE_DIR:-}"
if [[ -z "$STATE_DIR" && -r "$ENV_FILE" ]]; then
  STATE_DIR="$(sed -n 's/^JEEVES_PULL_STATE_DIR=//p' "$ENV_FILE" | tail -n 1)"
fi
STATE_DIR="${STATE_DIR:-/srv/jeeves/state}"
# Mounted read-only into the containers for the health checks (ADR 0081); created here as user
# jeeves so that Docker does not create it as root.
mkdir -p "$STATE_DIR"

# One deployment at a time (checkout, re-execution and rollout confirmation). The lock file
# descriptor survives the exec below, so the re-executed script keeps the lock.
if [[ "${JEEVES_DEPLOY_LOCK_HELD:-}" != "$STATE_DIR" ]]; then
  exec 9>"$STATE_DIR/deploy.lock"
  if command -v flock >/dev/null 2>&1; then
    flock 9
  fi
  export JEEVES_DEPLOY_LOCK_HELD="$STATE_DIR"
fi

git fetch --tags --prune origin
# Refs come from GitHub Actions (already validated) or from the operator.
if git show-ref --verify --quiet "refs/remotes/origin/$REF"; then
  git checkout --force -B "$REF" "origin/$REF"
else
  git checkout --force --detach "$REF"
fi

# Bash keeps executing the script it started with, even after the checkout replaced the file.
# Continue with the checked-out version so that a change to this script takes effect in the
# same deployment (otherwise the new compose file meets the old steps).
if [[ "${JEEVES_DEPLOY_REEXEC:-}" != "$REF" ]]; then
  JEEVES_DEPLOY_REEXEC="$REF" exec "$APP_DIR/deploy/deploy.sh" "$REF"
fi

export JEEVES_REVISION
JEEVES_REVISION="$(git rev-parse --short=12 HEAD)"
full_sha="$(git rev-parse HEAD)"
compose=(docker compose -f deploy/compose.yaml --env-file "$ENV_FILE")
# The rollout confirmation (full SHA) is only written after the smoke test below.
confirmation="$STATE_DIR/rollout-confirmed"

echo "Building image for $REF ($JEEVES_REVISION) ..."
"${compose[@]}" build --pull web
# migrate, web and worker share the image tag; only one build is needed.

# The proxy network is external (shared with a reverse proxy container); create it once.
proxy_network="$(sed -n 's/^JEEVES_PROXY_NETWORK=//p' "$ENV_FILE" | tail -n 1)"
if [[ -z "$proxy_network" || "$proxy_network" == "jeeves-proxy" ]]; then
  # Default network of our own: create it once.
  proxy_network="jeeves-proxy"
  docker network inspect "$proxy_network" >/dev/null 2>&1 || docker network create "$proxy_network" >/dev/null
elif ! docker network inspect "$proxy_network" >/dev/null 2>&1; then
  # A configured network belongs to the proxy; creating it here would hide a typo.
  echo "ERROR: Docker network '$proxy_network' (JEEVES_PROXY_NETWORK) does not exist." >&2
  echo "List networks: docker network ls; see docs/deployment.md, section Reverse proxy." >&2
  exit 1
fi

"${compose[@]}" up -d db ollama
model="$(sed -n 's/^JEEVES_EMBEDDINGS_MODEL=//p' "$ENV_FILE" | tail -n 1)"
model="${model:-bge-m3}"
# Idempotent: downloads only if the model is missing or outdated.
for _ in $(seq 1 30); do
  "${compose[@]}" exec -T ollama ollama list >/dev/null 2>&1 && break
  sleep 2
done
"${compose[@]}" exec -T ollama ollama pull "$model" >/dev/null

# The old confirmation no longer describes what is about to run (also on rollback or failure).
rm -f "$confirmation"

# Runs the migrate one-shot first (depends_on), then replaces web and worker.
"${compose[@]}" up -d --remove-orphans --wait web worker

# Smoke test through the published port, as the reverse proxy sees it.
bind="$("${compose[@]}" port web 8000)"
status="000"
for _ in $(seq 1 30); do
  status="$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: localhost' \
    -H 'X-Forwarded-Proto: https' "http://$bind/anmelden/" || true)"
  [[ "$status" == "200" ]] && break
  sleep 1
done
if [[ "$status" != "200" ]]; then
  echo "ERROR: http://$bind/anmelden/ answers $status instead of 200." >&2
  "${compose[@]}" logs --tail 50 web migrate >&2 || true
  exit 1
fi

# Startup, migrations and the HTTP smoke test succeeded: confirm this rollout atomically.
tmp_confirmation="$(mktemp "$STATE_DIR/.rollout-confirmed.XXXXXX")"
printf '%s\n' "$full_sha" >"$tmp_confirmation"
chmod 0644 "$tmp_confirmation"
mv -f "$tmp_confirmation" "$confirmation"

# Keep the current and the previous image (rollback), drop older ones.
docker image ls jeeves-app --format '{{.Tag}}' \
  | grep -vx -e "$JEEVES_REVISION" -e latest \
  | tail -n +2 \
  | xargs -r -I{} docker image rm "jeeves-app:{}" >/dev/null || true

echo "Deployment of $REF ($JEEVES_REVISION) complete."
