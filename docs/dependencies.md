# Dependencies

Python dependencies are declared in `pyproject.toml` and pinned in `uv.lock` (ADR 0115). The
lock covers the runtime dependencies and both extras (`dev`, `prod`) in one resolution, for
every supported Python version (`requires-python`, currently 3.12 and 3.13). CI and the
production image install only from the lock; neither resolves versions of its own.

Tool: [uv](https://docs.astral.sh/uv/), pinned to the same version in
`.github/workflows/ci.yml` and the `Dockerfile` (`UV_VERSION`). Update both together.

## Install

```bash
uv sync --locked --extra dev --extra prod   # creates .venv with exactly the locked versions
. .venv/bin/activate
```

`--locked` stops with an error if `uv.lock` does not match `pyproject.toml` instead of
quietly re-resolving. Without uv, `pip install -e ".[dev]"` still works but resolves freely:
fine for a quick look, not for anything you compare with CI or production.

## Where the lock is enforced

| Place | Command | Fails when |
|-------|---------|------------|
| CI, job `test` | `uv lock --check`, then `uv sync --locked --extra dev --extra prod` | `pyproject.toml` changed without a new lock |
| CI, job `image` and the box | `uv sync --locked --no-dev --extra prod` in the `Dockerfile` | same; the deployment stops before anything is replaced |

The image therefore runs the same versions of every shared package that CI tested; it only
leaves out the `dev` extra.

## Add or change a dependency

1. Edit `pyproject.toml` (bounds as today: a lower bound, an upper bound where a major version
   is known to break).
2. `uv lock` (resolves only what changed; everything else keeps its locked version).
3. `uv sync --locked --extra dev --extra prod` and run the checks from `CLAUDE.md`.
4. Commit `pyproject.toml` and `uv.lock` together.

## Update versions

- One package: `uv lock --upgrade-package <name>` (e.g. `uv lock --upgrade-package django`).
- Everything within the bounds: `uv lock --upgrade`. Prefer separate, small PRs; the lock diff
  shows exactly which versions moved.

Then step 3 and 4 above. The merge deploys the new versions like any other change.

## Roll back

A dependency change is an ordinary commit, so it rolls back like code:

- **Before the next deploy:** `git revert <commit>` (brings back the old `pyproject.toml` and
  `uv.lock` together), open a PR, merge.
- **Production right now:** deploy an earlier commit, see the rollback in
  [deployment.md](deployment.md) (Actions → Deploy → Run workflow with the SHA, or
  `deploy/deploy.sh <sha>` on the box). The image is rebuilt from that commit's lock.
- **Only one package:** pin it in `pyproject.toml` (`"name==x.y.z"` or `"<x.y"`), `uv lock`, PR.

Never edit `uv.lock` by hand and never fix a drift by installing a package into the running
container; the next deployment would silently undo it.
