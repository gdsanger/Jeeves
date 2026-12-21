"""Turn the implementation patch into one draft pull request and post the plan (ADR 0139).

Runs after the agents ended, in a job without any model. The patch is data: it is applied with
``git apply``, never executed. It may not touch ``.github/`` (workflows and agent scripts stay
human-made), and it must change something. The branch ``jeeves/issue-<n>`` is new; an existing
branch stops the run instead of being overwritten. The pull request targets ``main`` as a draft
and closes the issue on merge, which stays with a person.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

MAX_COMMENT = 60_000
MAX_SUMMARY = 20_000
BOT = "github-actions[bot]"
BOT_MAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def positive_number(value):
    if re.fullmatch(r"[1-9][0-9]{0,9}", value or ""):
        return int(value)
    raise SystemExit("Expected a positive GitHub record number.")


def run(*args, capture=False):
    result = subprocess.run(args, check=True, text=True, capture_output=capture)
    return result.stdout if capture else ""


def api(method, path, *fields):
    args = ["gh", "api", "--method", method, path]
    for field in fields:
        args += ["-F" if field.startswith(("body=@", "draft=")) else "-f", field]
    return json.loads(run(*args, capture=True) or "{}")


def text(path, limit):
    try:
        data = Path(path).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    return data if len(data) <= limit else data[:limit] + "\n\n_(gekürzt)_"


def ruff_version(lock=Path("uv.lock")):
    """The ruff version pinned in the base's uv.lock, read before the patch is applied."""
    found = re.search(r'name = "ruff"\nversion = "([0-9][0-9A-Za-z.+-]{0,40})"', lock.read_text())
    if not found:
        raise SystemExit("uv.lock pins no ruff version.")
    return found.group(1)


def tidy(paths, version):
    """Format and lint-fix the changed Python files, as CI checks them. Claude has no shell in
    the agent job, so it cannot run ruff itself; ruff only reads the files, it runs none."""
    files = [p for p in paths if p.endswith(".py") and Path(p).is_file()]
    if not files:
        return
    ruff = ["pipx", "run", f"ruff=={version}"]
    subprocess.run([*ruff, "check", "--fix", "--quiet", "--", *files], check=False)
    subprocess.run([*ruff, "format", "--quiet", "--", *files], check=True)
    run("git", "add", "--", *files)


def forbidden(paths):
    return [p for p in paths if p == ".github" or p.startswith(".github/") or p.startswith(".git/")]


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    issue = positive_number(os.environ["JEEVES_AGENT_ISSUE"])
    base = os.environ["JEEVES_AGENT_BASE"]
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise SystemExit("Invalid base revision.")
    folder = Path(os.environ["JEEVES_AGENT_DIR"])
    patch = folder / "implementation.patch"
    if not patch.is_file() or patch.stat().st_size == 0:
        raise SystemExit("The implementation produced no patch.")
    if run("git", "rev-parse", "HEAD", capture=True).strip() != base:
        raise SystemExit("The checkout is not the base the agent worked on.")

    branch = f"jeeves/issue-{issue}"
    remote = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", branch], capture_output=True
    )
    if remote.returncode == 0:
        raise SystemExit(f"Branch {branch} already exists; nothing is overwritten.")

    version = ruff_version()
    run("git", "apply", "--index", "--whitespace=nowarn", str(patch))
    changed = run("git", "diff", "--cached", "--name-only", "-z", capture=True).split("\0")
    changed = [p for p in changed if p]
    if not changed:
        raise SystemExit("The patch changes nothing.")
    if blocked := forbidden(changed):
        raise SystemExit("The patch touches protected paths: " + ", ".join(blocked[:10]))
    tidy(changed, version)

    data = api("GET", f"repos/{repo}/issues/{issue}")
    if data.get("number") != issue or "pull_request" in data:
        raise SystemExit("The approved GitHub reference must be an issue.")
    title = " ".join(str(data.get("title") or f"Issue {issue}").split())[:200]

    temp = Path(os.environ["RUNNER_TEMP"])
    message = temp / "commit.txt"
    message.write_text(f"feat: {title}\n\nCloses #{issue}\n", encoding="utf-8")
    run("git", "switch", "--create", branch)
    run(
        "git",
        "-c",
        f"user.name={BOT}",
        "-c",
        f"user.email={BOT_MAIL}",
        "commit",
        "--no-verify",
        "--file",
        str(message),
    )
    run("git", "push", "origin", f"HEAD:refs/heads/{branch}")

    body = temp / "pull.md"
    body.write_text(
        f"Closes #{issue}\n\n"
        "Umgesetzt vom Jeeves-Agenten: Plan mit Codex (im Issue), Umsetzung mit Claude, "
        "Review mit Codex (als Kommentar an diesem PR). Prüfen und mergen tut ein Mensch.\n\n"
        "## Zusammenfassung der Umsetzung\n\n"
        + (text(folder / "claude.md", MAX_SUMMARY) or "_(keine Zusammenfassung)_")
        + "\n",
        encoding="utf-8",
    )
    pull = api(
        "POST",
        f"repos/{repo}/pulls",
        f"title={title}",
        f"head={branch}",
        "base=main",
        "draft=true",
        f"body=@{body}",
    )
    number = pull.get("number")
    if type(number) is not int:
        raise SystemExit("GitHub returned no pull request number.")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as outputs:
        outputs.write(f"pull={number}\n")

    plan = text(folder / "codex.md", MAX_COMMENT)
    if plan:
        comment = temp / "plan.md"
        comment.write_text(
            f"### Jeeves · Plan (Codex)\n\nUmsetzung als Draft-PR #{number}.\n\n{plan}\n",
            encoding="utf-8",
        )
        api("POST", f"repos/{repo}/issues/{issue}/comments", f"body=@{comment}")

    # A PR opened with the workflow token starts no pull_request run; start CI on its branch.
    ci = subprocess.run(
        ["gh", "workflow", "run", "ci.yml", "--repo", repo, "--ref", branch],
        capture_output=True,
        text=True,
    )
    if ci.returncode != 0:
        print("CI could not be started on the branch:", ci.stderr.strip()[:500], file=sys.stderr)


if __name__ == "__main__":
    main()
