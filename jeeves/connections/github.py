"""GitHub, read-only, for context sync and improvement tracking (ADR 0105, ADR 0134).

``GitHubClient`` sends only ``GET`` requests to an allow-list of reading paths of the REST API
(``api.github.com``); anything else is refused before a request leaves Jeeves. The token is the
encrypted secret of the connection ``github`` (``Connection.Kind.GITHUB``), the same read-only
token the code research clones with (ADR 0057); it travels only in the ``Authorization`` header.
File and issue text is data, never an instruction to Jeeves.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from urllib.parse import quote

import httpx
from django.conf import settings

from .models import Connection

API = "https://api.github.com"
PAGE_SIZE = 100
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Reading paths only. A path that matches none of these never leaves Jeeves.
OWNER_WILDCARD = re.compile(r"^([A-Za-z0-9_.-]+)/\*$")
READ_PATHS = (
    re.compile(r"^/user/repos$"),
    re.compile(r"^/repos/[^/]+/[^/]+$"),
    re.compile(r"^/repos/[^/]+/[^/]+/contents(/[^?#]*)?$"),
    re.compile(r"^/repos/[^/]+/[^/]+/git/blobs/[0-9a-f]{40,64}$"),
    re.compile(r"^/repos/[^/]+/[^/]+/issues$"),
    re.compile(r"^/repos/[^/]+/[^/]+/issues/[0-9]+$"),
    re.compile(r"^/repos/[^/]+/[^/]+/pulls$"),
    re.compile(r"^/repos/[^/]+/[^/]+/pulls/[0-9]+$"),
    re.compile(r"^/repos/[^/]+/[^/]+/issues/\d+/comments$"),
    re.compile(r"^/repos/[^/]+/[^/]+/compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}$"),
)
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = re.compile(r"^[A-Za-z0-9_.-]{1,100}(/[A-Za-z0-9_.-]{1,100}){0,3}$")
REF_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
FILE_MAX_BYTES = 256 * 1024


class GitHubError(Exception):
    def __init__(self, message: str, *, status: int = 0, reason: str = "github_error"):
        super().__init__(message)
        self.status = status
        self.reason = reason


def valid_repo(repo) -> bool:
    return isinstance(repo, str) and bool(REPO_PATTERN.fullmatch(repo)) and ".." not in repo


def valid_path(path) -> bool:
    """A folder inside a repository: relative, no ``..``, no empty parts."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return False
    parts = path.strip("/").split("/")
    return all(p and p not in (".", "..") for p in parts)


class GitHubClient:
    """Read-only client for one GitHub connection (secret = token)."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        if connection.kind != Connection.Kind.GITHUB:
            raise GitHubError("Not a GitHub connection.", reason="wrong_kind")
        if not connection.has_secret:
            raise GitHubError("The GitHub connection has no token.", reason="config_invalid")
        self.connection = connection
        self.http = http or httpx.Client(timeout=settings.JEEVES_GITHUB_HTTP_TIMEOUT)

    def get(self, path: str, params: dict | None = None):
        if not any(p.match(path) for p in READ_PATHS):
            raise GitHubError(f"Path {path!r} is not read-only.", reason="not_read_only")
        try:
            response = self.http.get(
                API + path,
                params=params or {},
                headers={
                    "Authorization": f"Bearer {self.connection.get_secret()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except httpx.HTTPError as exc:
            raise GitHubError("GitHub is not reachable.", reason="unreachable") from exc
        self._check_status(response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubError("GitHub answered without JSON.", reason="bad_response") from exc

    @staticmethod
    def _check_status(code: int) -> None:
        if code == 404:
            raise GitHubError("Not found on GitHub.", status=404, reason="not_found")
        if code in (401, 403):
            raise GitHubError("GitHub refused the token.", status=code, reason="forbidden")
        if code >= 400:
            raise GitHubError("GitHub request failed.", status=code, reason="http_error")

    def _get_bounded(self, path: str, params: dict, limit: int):
        """Like ``get`` but the body is read in chunks and refused beyond ``limit`` bytes."""
        if not any(p.match(path) for p in READ_PATHS):
            raise GitHubError(f"Path {path!r} is not read-only.", reason="not_read_only")
        too_large = GitHubError("The GitHub answer is too large.", reason="too_large")
        try:
            with self.http.stream(
                "GET",
                API + path,
                params=params,
                headers={
                    "Authorization": f"Bearer {self.connection.get_secret()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            ) as response:
                self._check_status(response.status_code)
                declared = response.headers.get("content-length", "")
                if declared.isascii() and declared.isdecimal() and int(declared) > limit:
                    raise too_large
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise too_large
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise GitHubError("GitHub is not reachable.", reason="unreachable") from exc
        try:
            return json.loads(b"".join(chunks))
        except ValueError as exc:
            raise GitHubError("GitHub answered without JSON.", reason="bad_response") from exc

    def repository(self, repo: str) -> dict:
        """The repository record; its name must be the requested one and ``private`` a boolean."""
        if not valid_repo(repo):
            raise GitHubError("Invalid repository.", reason="bad_target")
        data = self.get(f"/repos/{repo}")
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("full_name"), str)
            or data["full_name"].lower() != repo.lower()
            or type(data.get("private")) is not bool
        ):
            raise GitHubError("Unexpected repository.", reason="bad_response")
        return data

    def file_text(self, repo: str, path: str, *, ref: str, max_bytes: int = FILE_MAX_BYTES) -> str:
        """One UTF-8 file at a branch, via the contents API; bounded and validated.

        The decoded file may have ``max_bytes`` at most; the JSON answer is cut off earlier than
        its base64 form could need. Anything that is not exactly this file is ``bad_response``.
        """
        if not valid_repo(repo) or not valid_path(path) or not REF_PATTERN.fullmatch(ref):
            raise GitHubError("Invalid repository, path or ref.", reason="bad_target")
        data = self._get_bounded(
            f"/repos/{repo}/contents/{quote(path)}", {"ref": ref}, max_bytes * 2 + 16 * 1024
        )
        if (
            not isinstance(data, dict)
            or data.get("type") != "file"
            or data.get("encoding") != "base64"
            or data.get("path") != path
            or not isinstance(data.get("content"), str)
            or type(data.get("size")) is not int
        ):
            raise GitHubError("Unexpected file answer.", reason="bad_response")
        if data["size"] > max_bytes:
            raise GitHubError("The file is too large.", reason="too_large")
        try:
            raw = base64.b64decode("".join(data["content"].split()), validate=True)
        except ValueError as exc:
            raise GitHubError("The file content is not base64.", reason="bad_response") from exc
        if len(raw) > max_bytes:
            raise GitHubError("The file is too large.", reason="too_large")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitHubError("The file is not UTF-8.", reason="bad_response") from exc

    def repositories(self) -> list[dict]:
        """Every repository the token can see (``/user/repos``; a fine-grained token sees only
        the repositories it was given)."""
        rows, page = [], 1
        while True:
            batch = self.get("/user/repos", {"per_page": PAGE_SIZE, "page": page})
            if not isinstance(batch, list):
                return rows
            rows += [r for r in batch if isinstance(r, dict)]
            if len(batch) < PAGE_SIZE:
                return rows
            page += 1

    def default_branch(self, repo: str) -> str:
        return str(self.get(f"/repos/{repo}").get("default_branch") or "main")

    def folder(self, repo: str, path: str) -> list[dict]:
        """Entries of one folder on the default branch; ``[]`` if the folder does not exist."""
        try:
            data = self.get(f"/repos/{repo}/contents/{quote(path.strip('/'))}")
        except GitHubError as exc:
            if exc.reason == "not_found":
                return []
            raise
        return data if isinstance(data, list) else []

    def blob_text(self, repo: str, sha: str) -> str:
        data = self.get(f"/repos/{repo}/git/blobs/{sha}")
        if data.get("encoding") != "base64":
            return str(data.get("content") or "")
        raw = base64.b64decode(str(data.get("content") or ""))
        return raw.decode("utf-8", errors="replace")

    def issues(self, repo: str, *, since: str = "") -> Iterator[dict]:
        """Issues (never pull requests), oldest change first, changed at or after ``since``."""
        page = 1
        while True:
            params = {
                "state": "all",
                "sort": "updated",
                "direction": "asc",
                "per_page": PAGE_SIZE,
                "page": page,
            }
            if since:
                params["since"] = since
            rows = self.get(f"/repos/{repo}/issues", params)
            if not isinstance(rows, list):
                return
            for row in rows:
                if isinstance(row, dict) and "pull_request" not in row:
                    yield row
            if len(rows) < PAGE_SIZE:
                return
            page += 1

    def comments(self, repo: str, number: int) -> list[dict]:
        """The first page of an issue's comments, oldest first."""
        rows = self.get(f"/repos/{repo}/issues/{int(number)}/comments", {"per_page": PAGE_SIZE})
        return rows if isinstance(rows, list) else []

    def issue(self, repo: str, number: int) -> dict:
        return self._record(repo, "issues", number)

    def pull_request(self, repo: str, number: int) -> dict:
        return self._record(repo, "pulls", number)

    def pulls_from_branch(self, repo: str, branch: str) -> list[dict]:
        """Pull requests (any state) whose head is ``branch`` of ``repo`` itself, first page."""
        owner = repo.split("/")[0] if valid_repo(repo) else ""
        if (
            not owner
            or not isinstance(branch, str)
            or not BRANCH.fullmatch(branch)
            or any(part in (".", "..") for part in branch.split("/"))
        ):
            raise GitHubError("Invalid repository or branch.", reason="bad_target")
        rows = self.get(
            f"/repos/{repo}/pulls",
            {"head": f"{owner}:{branch}", "state": "all", "per_page": 10},
        )
        return rows if isinstance(rows, list) else []

    def compare(self, repo: str, base: str, head: str) -> dict:
        """Compare two full commit SHAs; the answer's base commit must be the requested one."""
        if (
            not valid_repo(repo)
            or not isinstance(base, str)
            or not isinstance(head, str)
            or not FULL_SHA.fullmatch(base)
            or not FULL_SHA.fullmatch(head)
        ):
            raise GitHubError("Invalid repository or commit.", reason="bad_target")
        data = self.get(f"/repos/{repo}/compare/{base}...{head}", {"per_page": 1})
        base_commit = data.get("base_commit") if isinstance(data, dict) else None
        if not isinstance(base_commit, dict) or base_commit.get("sha") != base:
            raise GitHubError("Unexpected comparison.", reason="bad_response")
        return data

    def _record(self, repo: str, collection: str, number: int) -> dict:
        if not valid_repo(repo) or type(number) is not int or number < 1:
            raise GitHubError("Invalid repository or number.", reason="bad_target")
        data = self.get(f"/repos/{repo}/{collection}/{number}")
        if (
            not isinstance(data, dict)
            or type(data.get("number")) is not int
            or data["number"] != number
        ):
            raise GitHubError("Unexpected GitHub record.", reason="bad_response")
        return data
