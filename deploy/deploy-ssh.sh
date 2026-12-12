#!/usr/bin/env bash
# Forced SSH command for the user "deploy" (GitHub Actions), see docs/deployment.md.
# Install: install -m 0755 -o root -g root deploy/deploy-ssh.sh /usr/local/bin/jeeves-deploy-ssh
# In ~deploy/.ssh/authorized_keys:
#   command="/usr/local/bin/jeeves-deploy-ssh",restrict ssh-ed25519 AAAA... github-actions-jeeves
# The only accepted argument (SSH_ORIGINAL_COMMAND) is a git ref: branch, tag or commit SHA.
set -euo pipefail

REF="${SSH_ORIGINAL_COMMAND:-main}"
if ! [[ "$REF" =~ ^[A-Za-z0-9._/-]{1,100}$ ]] || [[ "$REF" == -* ]] || [[ "$REF" == *..* ]]; then
  echo "Rejected: invalid ref '$REF'" >&2
  exit 2
fi

DEPLOY_SCRIPT="${JEEVES_DEPLOY_SCRIPT:-/srv/jeeves/app/deploy/deploy.sh}"
logger -t jeeves-deploy "Deployment of $REF started (${SSH_CLIENT%% *})"
if sudo -H -u jeeves "$DEPLOY_SCRIPT" "$REF"; then
  logger -t jeeves-deploy "Deployment of $REF succeeded"
else
  STATUS=$?
  logger -t jeeves-deploy "Deployment of $REF failed (exit $STATUS)"
  exit "$STATUS"
fi
