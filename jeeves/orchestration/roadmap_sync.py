"""Reconcile the repository roadmap with verified development evidence (ADR 0138).

Read-only towards GitHub, no model, no background work: on demand the fixed file
``docs/roadmap.md`` on ``main`` of the improvement repository is read, compared with the local
J24 publication ledger, the J25 tracking snapshots and the J27 rollout evidence, and a
deterministic unified diff is built. Only a marker-delimited evidence table is ever changed;
the backlog (checkboxes, titles, scope, priorities) stays under human control. Only the person's
own explicit roadmap mappings count, and only rows built from static labels and validated
same-repository links reach the patch.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

from django.core.exceptions import ImproperlyConfigured

from jeeves.connections.github import FULL_SHA, GitHubClient, GitHubError, valid_repo
from jeeves.core.crypto import SecretUnreadable

from . import improvement_issues, improvement_tracking, improvements
from .models import ImprovementProposal, ImprovementTracking

ROADMAP_PATH = "docs/roadmap.md"
REF = "main"
START = "<!-- jeeves:roadmap-evidence:start -->"
END = "<!-- jeeves:roadmap-evidence:end -->"
TABLE_HEAD = "| ID | Issue | Pull requests | Deployment |"
TABLE_SEP = "| --- | --- | --- | --- |"
HEADING = "#### Development evidence"
NOTE = "This table records linked development evidence. Maintainers set completion in the backlog."
BACKLOG_HEAD = ["Done", "ID", "Deliverable", "Priority", "Effort", "Requires"]
ID_PATTERN = re.compile(r"J[0-9]{2}")
SECTION_HEADING = re.compile(r"^### J28 ")
ANY_HEADING = re.compile(r"^#{1,6} ")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
CELL_BOUNDARY = re.compile(r"(?<!\\)\|")
SEPARATOR_CELL = re.compile(r":?-{3,}:?")
PULL_LABELS = {
    "draft": "draft",
    "open": "open",
    "merged": "merged",
    "closed": "closed without merge",
}
ISSUE_LABELS = {"open": "open", "closed": "closed"}
EMPTY = "—"


class RoadmapError(Exception):
    """The roadmap cannot be reconciled; ``code`` says why (all are recoverable)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Pull:
    number: int
    state: str
    merge_sha: str
    deployment: str | None
    rollout_revision: str | None = None


@dataclass(frozen=True)
class Row:
    roadmap_id: str
    repo: str
    issue_number: int
    issue_state: str
    pulls: tuple[Pull, ...]


@dataclass
class Reconciliation:
    source_sha: str
    patch: str = ""
    changes: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    fingerprint: str = ""

    @property
    def empty(self):
        return not self.patch


# --- Markdown structure ----------------------------------------------------------------


def _cells(line):
    if line is None:
        return None
    text = line.strip()
    cells = CELL_BOUNDARY.split(text)
    if len(cells) < 2:
        return None
    if text.startswith("|"):
        cells = cells[1:]
    if text.endswith("|") and cells[-1] == "":
        cells = cells[:-1]
    return [cell.strip() for cell in cells]


def _outside_fences(lines):
    """Keep normal Markdown lines at their original offsets and mask fenced code."""
    visible = []
    fence = None
    for line in lines:
        match = FENCE.match(line)
        if fence:
            visible.append(None)
            if (
                match
                and match[1][0] == fence[0]
                and len(match[1]) >= len(fence)
                and not match[2].strip()
            ):
                fence = None
        elif match and (match[1][0] == "~" or "`" not in match[2]):
            visible.append(None)
            fence = match[1]
        else:
            visible.append(line)
    if fence:
        raise RoadmapError("malformed")
    return visible


def _split(text):
    """Content lines of a roadmap with a final newline and no carriage returns."""
    if "\r" in text or not text.endswith("\n"):
        raise RoadmapError("malformed")
    return text[:-1].split("\n")


def backlog_ids(lines):
    """How often each ID occurs in the backlog table (exactly one table is required)."""
    lines = _outside_fences(lines)
    heads = [i for i, line in enumerate(lines) if _cells(line) == BACKLOG_HEAD]
    if len(heads) != 1:
        raise RoadmapError("malformed")
    start = heads[0]
    separator = _cells(lines[start + 1]) if start + 1 < len(lines) else None
    if (
        separator is None
        or len(separator) != len(BACKLOG_HEAD)
        or not all(SEPARATOR_CELL.fullmatch(cell) for cell in separator)
    ):
        raise RoadmapError("malformed")
    counts = {}
    for line in lines[start + 2 :]:
        if line is None or not line.strip() or ANY_HEADING.match(line):
            break
        cells = _cells(line)
        if cells is None or len(cells) != len(BACKLOG_HEAD):
            raise RoadmapError("malformed")
        if ID_PATTERN.fullmatch(cells[1]):
            counts[cells[1]] = counts.get(cells[1], 0) + 1
    if not counts:
        raise RoadmapError("malformed")
    return counts


def _evidence_span(lines):
    """``(start, end)`` line indexes of the markers, or ``None`` when there is no section."""
    lines = _outside_fences(lines)
    starts = [i for i, line in enumerate(lines) if line == START]
    ends = [i for i, line in enumerate(lines) if line == END]
    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or starts[0] > ends[0]:
        raise RoadmapError("malformed")
    return starts[0], ends[0]


def _existing_rows(lines, span):
    body = lines[span[0] + 1 : span[1]]
    if body[:2] != [TABLE_HEAD, TABLE_SEP]:
        raise RoadmapError("malformed")
    rows, seen = [], set()
    for line in body[2:]:
        cells = _cells(line)
        if cells is None or len(cells) != 4 or not ID_PATTERN.fullmatch(cells[0]):
            raise RoadmapError("malformed")
        if cells[0] in seen:
            raise RoadmapError("malformed")
        seen.add(cells[0])
        rows.append((cells[0], line))
    return rows


def _insertion_point(lines):
    """Directly after the J28 brief: after the last non-blank line before the next heading."""
    visible = _outside_fences(lines)
    heads = [
        i for i, line in enumerate(visible) if line is not None and SECTION_HEADING.match(line)
    ]
    if len(heads) != 1:
        raise RoadmapError("malformed")
    end = len(lines)
    for i in range(heads[0] + 1, len(lines)):
        if visible[i] is not None and ANY_HEADING.match(visible[i]):
            end = i
            break
    while end > heads[0] + 1 and not lines[end - 1].strip():
        end -= 1
    return end


# --- Rows ------------------------------------------------------------------------------


def _url(repo, kind, ref):
    return f"https://github.com/{repo}/{kind}/{ref}"


def _deployments(cell, repo):
    """Deployment observations a published row already holds: ``{pull number: merge sha}``."""
    pattern = re.compile(
        r"\[([0-9a-f]{7})\]\("
        + re.escape(_url(repo, "commit", ""))
        + r"([0-9a-f]{40})\) \(#([1-9][0-9]{0,9})\)"
    )
    return {
        int(number): sha for short, sha, number in pattern.findall(cell) if sha.startswith(short)
    }


def render_row(row, existing=None):
    """One table row of static labels and validated links. ``existing`` is a published line."""
    kept = {}
    if existing is not None:
        cells = _cells(existing)
        kept = _deployments(cells[3], row.repo) if cells and len(cells) == 4 else {}
    pulls, deployed = [], []
    for pull in sorted(row.pulls, key=lambda p: p.number):
        pulls.append(
            f"[#{pull.number}]({_url(row.repo, 'pull', pull.number)}) {PULL_LABELS[pull.state]}"
        )
        sha = ""
        if pull.state == "merged" and FULL_SHA.fullmatch(pull.merge_sha):
            if pull.deployment == "deployed" or (
                # A later rollout must not retract an observation that was true when published.
                pull.deployment == "unconfirmed" and kept.get(pull.number) == pull.merge_sha
            ):
                sha = pull.merge_sha
        if sha:
            deployed.append(f"[{sha[:7]}]({_url(row.repo, 'commit', sha)}) (#{pull.number})")
    issue = f"[#{row.issue_number}]({_url(row.repo, 'issues', row.issue_number)})"
    issue = f"{issue} {ISSUE_LABELS[row.issue_state]}"
    return (
        f"| {row.roadmap_id} | {issue} | {', '.join(pulls) or EMPTY} | "
        f"{', '.join(deployed) or EMPTY} |"
    )


def _apply(lines, rows):
    """New content lines and the list of changed rows ``(id, 'added' | 'updated', line)``."""
    if not rows:
        return lines, []
    span = _evidence_span(lines)
    if span is None:
        placed, changes = [], []
        for roadmap_id in sorted(rows):
            line = render_row(rows[roadmap_id])
            placed.append(line)
            changes.append((roadmap_id, "added", line))
        block = ["", HEADING, "", NOTE, "", START, TABLE_HEAD, TABLE_SEP, *placed, END]
        at = _insertion_point(lines)
        return [*lines[:at], *block, *lines[at:]], changes
    existing = _existing_rows(lines, span)
    changes = []
    for roadmap_id in sorted(rows):
        ids = [found for found, _line in existing]
        index = ids.index(roadmap_id) if roadmap_id in ids else None
        if index is not None:
            line = render_row(rows[roadmap_id], existing[index][1])
            if line != existing[index][1]:
                existing[index] = (roadmap_id, line)
                changes.append((roadmap_id, "updated", line))
            continue
        line = render_row(rows[roadmap_id])
        at = next((i for i, found in enumerate(ids) if found > roadmap_id), len(ids))
        existing.insert(at, (roadmap_id, line))
        changes.append((roadmap_id, "added", line))
    body = [TABLE_HEAD, TABLE_SEP, *(line for _, line in existing)]
    return [*lines[: span[0] + 1], *body, *lines[span[1] :]], changes


def make_patch(old, new):
    """A deterministic ``git apply`` compatible unified diff, empty when nothing changed."""
    diff = list(
        difflib.unified_diff(
            [f"{line}\n" for line in old],
            [f"{line}\n" for line in new],
            fromfile=f"a/{ROADMAP_PATH}",
            tofile=f"b/{ROADMAP_PATH}",
            n=3,
        )
    )
    if not diff:
        return ""
    return f"diff --git a/{ROADMAP_PATH} b/{ROADMAP_PATH}\n" + "".join(diff)


# --- Evidence --------------------------------------------------------------------------


def _healthy(entry):
    """A cached read counts only if it finished without error and none is in flight."""
    if entry.checked_at is None or entry.error or not entry.state:
        return False
    return entry.attempted_at is None or entry.attempted_at <= entry.checked_at


def _evidence(user, repo, counts):
    """Rows for the person's eligible mappings and one finding per mapping that is not."""
    rows, findings = {}, []
    revision = improvement_tracking.confirmed_revision()
    mapped = (
        improvements.list_for(user)
        .filter(status=ImprovementProposal.Status.APPROVED)
        .exclude(roadmap_id="")
        .order_by("roadmap_id", "pk")
    )
    for improvement in mapped:
        roadmap_id = improvement.roadmap_id
        code = _mapping_finding(improvement, counts)
        row = None
        if code is None:
            row, code = _row(improvement, repo, revision)
        if row is None:
            findings.append({"improvement": improvement, "roadmap_id": roadmap_id, "code": code})
        else:
            rows[roadmap_id] = row
    return rows, findings


def _mapping_finding(improvement, counts):
    if not ID_PATTERN.fullmatch(improvement.roadmap_id):
        return "unknown_id"
    found = counts.get(improvement.roadmap_id, 0)
    if found == 0:
        return "unknown_id"
    if found > 1:
        return "ambiguous_id"
    return None


def _row(improvement, repo, revision):
    issue = improvement_issues.state(improvement)["issue"]
    if issue is None:
        return None, "no_issue"
    issue_repo, number = issue["ref"].rsplit("#", 1)
    if issue_repo.lower() != repo.lower():
        return None, "other_repo"
    number = int(number)
    tracking = ImprovementTracking.objects.filter(improvement=improvement).first()
    if (
        tracking is None
        or tracking.repo.lower() != repo.lower()
        or tracking.number != number
        or tracking.state not in ISSUE_LABELS
        or not _healthy(tracking)
    ):
        return None, "unavailable"
    pulls = []
    for pull in tracking.pull_requests.order_by("number"):
        if pull.state not in PULL_LABELS or not _healthy(pull) or pull.number < 1:
            return None, "unavailable"
        deployment = improvement_tracking.deployment_evidence(pull, revision)["deployment"]
        rollout = revision if deployment in ("deployed", "absent") else None
        pulls.append(Pull(pull.number, pull.state, pull.merge_sha, deployment, rollout))
    return Row(improvement.roadmap_id, repo, number, tracking.state, tuple(pulls)), ""


# --- Entry point -----------------------------------------------------------------------

_REASONS = {
    "not_found": "missing",
    "too_large": "too_large",
    "bad_response": "malformed",
    "bad_target": "malformed",
}


def _fingerprint(user, source_sha, rows, findings, patch):
    payload = json.dumps(
        {
            "user": user.pk,
            "source": source_sha,
            "rows": [asdict(rows[key]) for key in sorted(rows)],
            "findings": [
                (item["improvement"].pk, item["roadmap_id"], item["code"]) for item in findings
            ],
            "patch": hashlib.sha256(patch.encode()).hexdigest(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def reconcile(user, *, client_factory=None):
    """Read the roadmap now and build the patch for the person's eligible mappings.

    Raises ``RoadmapError`` (``config``, ``missing``, ``unavailable``, ``too_large``,
    ``malformed`` or ``private``); nothing is stored and nothing is written to GitHub.
    """
    repo = improvement_issues.destination()
    if not valid_repo(repo):
        raise RoadmapError("config")
    connection = improvement_tracking.connection_for(repo)
    if connection is None:
        raise RoadmapError("config")
    try:
        client = (client_factory or GitHubClient)(connection)
        text = client.file_text(repo, ROADMAP_PATH, ref=REF)
        lines = _split(text)
        counts = backlog_ids(lines)
        rows, findings = _evidence(user, repo, counts)
        # Existing sections must be well formed even when nothing is to be changed.
        span = _evidence_span(lines)
        if span is not None:
            _existing_rows(lines, span)
        if rows and client.repository(repo)["private"]:
            raise RoadmapError("private")
    except GitHubError as exc:
        raise RoadmapError(_REASONS.get(exc.reason, "unavailable")) from exc
    except (SecretUnreadable, ImproperlyConfigured) as exc:
        raise RoadmapError("config") from exc
    new, changes = _apply(lines, rows)
    patch = make_patch(lines, new)
    source_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    result = Reconciliation(source_sha=source_sha, patch=patch, changes=[], issues=findings)
    for roadmap_id, action, _line in changes:
        result.changes.append({"roadmap_id": roadmap_id, "action": action, "row": rows[roadmap_id]})
    result.fingerprint = _fingerprint(user, source_sha, rows, findings, patch)
    return result
