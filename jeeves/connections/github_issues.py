"""Creating GitHub issues, as a built-in tool behind the tool gate (ADR 0106).

The one write Jeeves makes to GitHub. It lives on its own connection kind (``gh_issues``, slug
``github-issues`` by default) with its own token, fine-grained with *Issues: read and write*
only, so the read-only token of the code research and the context sync (ADR 0057, ADR 0105)
stays read-only.

``create_issue`` is offered like an MCP tool: it is in the catalogue, blocked until a person
classifies it (as *write*), counts against the connection's daily write limit and is never
retried. Its target is the repository (``repo``), preset as target argument, so it comes from a
rule or the task's own inputs, never from model output. Title and body are text, sent as they
are; nothing else (labels, assignees, milestones) can be set.

A fine-grained token belongs to one owner (a user or an organisation), so there may be one
connection per owner. ``config.owners`` and ``config.repos`` say which repositories a
connection serves, and the tool refuses any other. ``connection_for`` picks the connection
for a repository by code: the one that names its owner or the repository; the default
connection (``JEEVES_GITHUB_ISSUES_CONNECTION``) only if it names none at all. Two that fit, or
none, is no guess: nothing is picked.
"""

from __future__ import annotations

import httpx
from django.conf import settings

from .catalogue import ToolSpec
from .github import API, valid_repo
from .mcp_client import ToolResult
from .models import Connection

TARGET_ARGS = {"create_issue": ["repo"]}
TITLE_MAX = 256
BODY_MAX = 60_000

TOOLS = [
    ToolSpec(
        name="create_issue",
        description=(
            "Create one issue in a GitHub repository with a title and a Markdown body. "
            "Returns the repository, the issue number and its link."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"},
                "title": {"type": "string", "minLength": 1, "maxLength": TITLE_MAX},
                "body": {"type": "string", "maxLength": BODY_MAX},
            },
            "required": ["repo", "title"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    )
]


def _error(reason: str) -> ToolResult:
    return ToolResult(is_error=True, texts=[reason], structured={"error": reason})


def allowed_repos(connection: Connection) -> list[str]:
    repos = (connection.config or {}).get("repos") or []
    return [r for r in repos if isinstance(r, str) and valid_repo(r)]


def allowed_owners(connection: Connection) -> list[str]:
    owners = (connection.config or {}).get("owners") or []
    return [o for o in owners if isinstance(o, str) and valid_repo(f"{o}/x")]


def serves(connection: Connection, repo: str) -> bool | None:
    """``True``/``False`` if the connection names owners or repositories, ``None`` if it
    names none (it then serves whatever its token may write)."""
    owners = {o.lower() for o in allowed_owners(connection)}
    repos = {r.lower() for r in allowed_repos(connection)}
    if not owners and not repos:
        return None
    return repo.split("/", 1)[0].lower() in owners or repo.lower() in repos


def connection_for(repo) -> Connection | None:
    """The enabled ``gh_issues`` connection that serves ``repo``, decided by code."""
    if not valid_repo(repo):
        return None
    candidates = list(
        Connection.objects.filter(enabled=True, kind=Connection.Kind.GITHUB_ISSUES).order_by("slug")
    )
    named = [c for c in candidates if serves(c, repo)]
    if len(named) == 1:
        return named[0]
    if named:
        return None  # two connections claim it: no guess
    default = next(
        (c for c in candidates if c.slug == settings.JEEVES_GITHUB_ISSUES_CONNECTION), None
    )
    return default if default is not None and serves(default, repo) is None else None


class GitHubIssueTools:
    """Same interface as ``McpClient`` (``list_tools``, ``call_tool``) for a ``gh_issues``
    connection."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        self.connection = connection
        self.http = http

    def list_tools(self) -> list[ToolSpec]:
        return list(TOOLS)

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        if name != "create_issue":
            return _error("unknown_tool")
        arguments = arguments if isinstance(arguments, dict) else {}
        repo = arguments.get("repo")
        title = arguments.get("title")
        body = arguments.get("body", "")
        if not valid_repo(repo):
            return _error("invalid_repo")
        if serves(self.connection, repo) is False:
            return _error("repo_not_allowed")
        if not isinstance(title, str) or not title.strip():
            return _error("empty_title")
        if not isinstance(body, str):
            return _error("invalid_body")
        if not self.connection.has_secret:
            return _error("config_invalid")
        http = self.http or httpx.Client(timeout=settings.JEEVES_GITHUB_HTTP_TIMEOUT)
        try:
            response = http.post(
                f"{API}/repos/{repo}/issues",
                json={"title": " ".join(title.split())[:TITLE_MAX], "body": body[:BODY_MAX]},
                headers={
                    "Authorization": f"Bearer {self.connection.get_secret()}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except httpx.HTTPError:
            return _error("unreachable")
        if response.status_code in (401, 403):
            return _error("forbidden")
        if response.status_code == 404:
            return _error("not_found")
        if response.status_code >= 400:
            return _error("http_error")
        try:
            data = response.json()
        except ValueError:
            return _error("bad_response")
        number = data.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return _error("bad_response")
        url = str(data.get("html_url") or "")
        return ToolResult(
            is_error=False,
            texts=[f"{repo}#{number}"],
            structured={"repo": repo, "number": number, "url": url},
        )
