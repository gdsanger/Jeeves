# ADR 0070: A second instance pulls the revision the primary instance runs

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0031, ADR 0063

## Context

A second, independent Jeeves instance runs on Christian's ISARtec server
(`jeeves.isarlabs.de`): same repository, its own `jeeves.env`, database and connections. The
primary instance is deployed by GitHub Actions over SSH after green CI (ADR 0031). The two
instances are kept strictly apart: nothing from the ISARtec side lives in the Perculasoft
repository or its GitHub settings, and nothing of the private instance reaches ISARtec.

## Decision

- The ISARtec instance is not pushed to; it pulls. A systemd timer
  (`deploy/systemd/jeeves-pull.timer`, every 10 minutes) runs `deploy/deploy-pull.sh` as user
  `jeeves`, which calls the same `deploy/deploy.sh` with the commit SHA.
- It pulls the branch `stable`, not `main`. The `Deploy` workflow moves `stable` to the
  deployed commit after the primary instance runs it and answers, and only to a commit of
  `main`. So a revision reaches ISARtec only after green CI and after it runs on the primary
  instance. A rollback on the primary (manual dispatch of an older commit of `main`) moves
  `stable` back and the ISARtec instance follows.
- `JEEVES_PULL_SOAK_MINUTES` adds a waiting time per new revision on the pulling side
  (default 0). The branch name is `JEEVES_PULL_REF` (default `stable`).
- Each revision is tried once. A failed deployment is recorded and not retried by the timer;
  the next revision is. A file `paused` in the state directory stops pulling (rollback by hand).
- The repository is public, so the server fetches over HTTPS without credentials.

## Alternatives

- A second deploy target in the workflow (GitHub environment with its own SSH secrets): not
  chosen. The Perculasoft repository would hold a key to the ISARtec server, the server would
  need an SSH port reachable from changing GitHub addresses, and the ISARtec side could not
  decide on its own when to update.
- A self-hosted GitHub runner on the ISARtec server: not chosen; it runs workflow code from the
  repository with access to the server and needs a registration token of the repository.
- Pulling `main` after checking the CI status through the GitHub API: not chosen; it would
  skip the proof on the primary instance and needs API calls instead of plain git.
- Watchtower or a registry image: not chosen for the same reasons as in ADR 0031.

## Consequences

- The `Deploy` workflow needs `contents: write` to move `stable`. Nothing else is pushed.
- The ISARtec instance is at most one timer interval (plus soak time) behind the primary.
- A manual deployment on the ISARtec server is overwritten by the next pull unless `paused`
  exists.
- A failed pull deployment shows only in `journalctl -t jeeves-deploy` and in the failed unit
  `jeeves-pull.service`; no notice in Jeeves (since ADR 0081 Jeeves reports it itself).
