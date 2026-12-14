#!/usr/bin/env bash
# Pull deployment for an instance that GitHub must not reach (ADR 0070), run as user "jeeves"
# by the systemd timer deploy/systemd/jeeves-pull.timer. See docs/deployment.md.
#
# Fetches the branch JEEVES_PULL_REF (default "stable"). The Deploy workflow moves that branch
# only after the tested commit runs on the primary instance, so this box follows the primary
# instead of main. A new commit is deployed with deploy.sh once it has been on the branch for
# JEEVES_PULL_SOAK_MINUTES (default 0). A commit that failed once is not tried again; a newer
# one is. `touch <state>/paused` stops pulling, e.g. for a rollback by hand.
set -euo pipefail

# The whole script is parsed before it runs: deploy.sh checks out a new revision, which may
# replace this file while it is still running.
main() {
  local app_dir="${JEEVES_APP_DIR:-/srv/jeeves/app}"
  local env_file="${JEEVES_ENV_FILE:-/etc/jeeves/jeeves.env}"
  local state_dir="${JEEVES_PULL_STATE_DIR:-/srv/jeeves/state}"
  local deploy_script="${JEEVES_DEPLOY_SCRIPT:-$app_dir/deploy/deploy.sh}"

  local ref soak
  ref="$(env_value JEEVES_PULL_REF "$env_file")"
  ref="${ref:-stable}"
  soak="$(env_value JEEVES_PULL_SOAK_MINUTES "$env_file")"
  soak="${soak:-0}"
  if ! [[ "$ref" =~ ^[A-Za-z0-9._/-]{1,100}$ ]] || [[ "$ref" == -* ]] || [[ "$ref" == *..* ]]; then
    echo "ERROR: invalid JEEVES_PULL_REF '$ref'" >&2
    return 2
  fi
  if ! [[ "$soak" =~ ^[0-9]{1,5}$ ]]; then
    echo "ERROR: JEEVES_PULL_SOAK_MINUTES must be a number of minutes, not '$soak'" >&2
    return 2
  fi

  mkdir -p "$state_dir"
  if [[ -e "$state_dir/paused" ]]; then
    echo "Paused ($state_dir/paused exists): nothing pulled."
    return 0
  fi
  exec 9>"$state_dir/pull.lock"
  if ! flock -n 9; then
    echo "Another pull is running: skipped."
    return 0
  fi

  git -C "$app_dir" fetch --quiet origin "refs/heads/$ref"
  local target deployed failed
  target="$(git -C "$app_dir" rev-parse FETCH_HEAD)"
  # Proof of life for the health checks in Jeeves (ADR 0075): the timer runs and GitHub answers.
  date +%s > "$state_dir/last-pull"
  deployed="$(cat "$state_dir/deployed" 2>/dev/null || true)"
  failed="$(cat "$state_dir/failed" 2>/dev/null || true)"

  if [[ "$target" == "$deployed" ]]; then
    return 0
  fi
  if [[ "$target" == "$failed" ]]; then
    echo "$target failed before and is not tried again (remove $state_dir/failed to retry)."
    return 0
  fi

  if (( soak > 0 )); then
    local now pending_sha pending_since
    now="$(date +%s)"
    read -r pending_sha pending_since 2>/dev/null < "$state_dir/pending" || true
    if [[ "${pending_sha:-}" != "$target" ]]; then
      echo "$target $now" > "$state_dir/pending"
      echo "New revision $target on $ref, deployed after $soak minutes."
      return 0
    fi
    if (( now - pending_since < soak * 60 )); then
      return 0
    fi
  fi

  echo "Deployment of $target ($ref) started"
  if "$deploy_script" "$target"; then
    echo "$target" > "$state_dir/deployed"
    rm -f "$state_dir/failed" "$state_dir/pending"
    echo "Deployment of $target ($ref) succeeded"
  else
    local status=$?
    echo "$target" > "$state_dir/failed"
    rm -f "$state_dir/pending"
    echo "Deployment of $target ($ref) failed (exit $status)" >&2
    return "$status"
  fi
}

env_value() {
  sed -n "s/^$1=//p" "$2" 2>/dev/null | tail -n 1
}

main "$@"
exit $?
