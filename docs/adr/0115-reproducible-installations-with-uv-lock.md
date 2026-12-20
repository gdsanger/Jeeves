# ADR 0115: Reproducible installations from one uv lock

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0031

## Context

`pyproject.toml` held only lower and some upper bounds. CI ran `pip install -e ".[dev]"`, the
image read the same bounds with a small script and installed them with pip, each resolving on
its own at its own moment. A deployment could run versions no CI run had seen, two builds of
the same commit could differ, and a broken release of any transitive package reached the box
without a change in the repository. There was no way to name the versions that ran, and so no
clean way to roll them back.

## Decision

- **One lock, `uv.lock`, committed.** It resolves the runtime dependencies and both extras
  (`dev`, `prod`) together, for every supported Python version. `requires-python` names them
  explicitly on both ends (`>=3.12,<3.14`); `.python-version` names the one CI and the image
  run (3.13).
- **Install only from the lock.** CI: `uv lock --check` and `uv sync --locked`. Image:
  `uv sync --locked --no-dev --extra prod` into `/opt/venv`. Neither resolves; a
  `pyproject.toml` changed without `uv lock` fails CI and stops the build on the box.
- **uv is pinned** to one version in CI and in the Dockerfile (from PyPI, so the box needs no
  extra registry); both change together.
- **The project is not installed** (`tool.uv.package = false`, as `packages = []` before).
- Updating and rolling back are documented in `docs/dependencies.md`: a dependency change is a
  normal commit of `pyproject.toml` and `uv.lock`, rolled back by revert or by deploying an
  earlier commit.

## Consequences

- The versions on the box are exactly the ones CI tested (minus dev tools) and can be read from
  the commit that is deployed.
- Updating a dependency is an explicit step (`uv lock --upgrade-package`), visible in review.
- Contributors need uv for a locked setup; `pip install -e ".[dev]"` still works for a quick
  look but is not what CI or production run.
- Not done: no `requirements.txt` export (one source only), no hash checking beyond what uv's
  lock records, no separate lock per Python version.
