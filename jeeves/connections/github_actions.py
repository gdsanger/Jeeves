"""Dispatching the agent workflow of an improvement, as a built-in tool behind the tool gate
(ADR 0135).

The connection kind ``gh_actions`` has its own fine-grained token (*Actions: read and write*,
one repository), separate from the read-only ``github`` and the ``gh_issues`` tokens. Its
``config.repo`` names the one repository it may dispatch in.

``dispatch_agent`` is offered like an MCP tool: blocked until a person classifies it as *write*,
counted against the daily write limit, never retried. Workflow (``jeeves-agent.yml``) and ref
(``main``) are fixed here, never arguments. The only inputs the workflow gets are ``role``,
``issue`` and ``pull`` (0 unless the role is ``review``); all four arguments, including the
repository, are target arguments that code builds, never a model.

GitHub answers a dispatch with 200 and the numeric ``workflow_run_id`` (REST version
2026-03-10). Only a positive integer counts; the link is built from it. Every other outcome
after the request left is ambiguous and stays a failure of the tool, so nothing retries it.
"""

from __future__ import annotations

import httpx
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from jeeves.core.crypto import SecretUnreadable

from .catalogue import ToolSpec
from .github import API, valid_repo
from .mcp_client import ToolResult
from .models import Connection

TOOL = "dispatch_agent"
TARGET_ARGS = {TOOL: ["repo", "role", "issue", "pull"]}
WORKFLOW = "jeeves-agent.yml"
REF = "main"
API_VERSION = "2026-03-10"
ROLES = ("plan", "implement", "review")
MAX_NUMBER = 2**31 - 1


class DispatchRefused(ValueError):
    """Local configuration prevents the request from being sent."""


TOOLS = [
    ToolSpec(
        name=TOOL,
        description=(
            "Start the Jeeves agent workflow for one stage of an improvement: role plan, "
            "implement or review, the GitHub issue number and, for a review, the pull request "
            "number. Returns the workflow run id and its link."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "repo": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"},
                "role": {"type": "string", "enum": list(ROLES)},
                "issue": {"type": "integer", "minimum": 1, "maximum": MAX_NUMBER},
                "pull": {"type": "integer", "minimum": 0, "maximum": MAX_NUMBER},
            },
            "required": ["repo", "role", "issue", "pull"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    )
]


def _error(reason: str) -> ToolResult:
    return ToolResult(is_error=True, texts=[reason], structured={"error": reason})


def _number(value, *, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= MAX_NUMBER


def configured_repo(connection: Connection) -> str:
    repo = connection.config.get("repo") if isinstance(connection.config, dict) else None
    return repo if valid_repo(repo) else ""


def connection_for(repo) -> Connection | None:
    """The one enabled ``gh_actions`` connection whose ``config.repo`` is ``repo``."""
    if not valid_repo(repo):
        return None
    named = [
        c
        for c in Connection.objects.filter(enabled=True, kind=Connection.Kind.GITHUB_ACTIONS)
        if configured_repo(c).lower() == repo.lower()
    ]
    return named[0] if len(named) == 1 else None


def run_url(repo: str, run_id: int) -> str:
    return f"https://github.com/{repo}/actions/runs/{run_id}"


def valid_run_id(value) -> bool:
    return type(value) is int and 0 < value < 2**63


class GitHubActionTools:
    """Same interface as ``McpClient`` (``list_tools``, ``call_tool``) for a ``gh_actions``
    connection."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        self.connection = connection
        self.http = http

    def list_tools(self) -> list[ToolSpec]:
        return list(TOOLS)

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        if name != TOOL:
            return _error("unknown_tool")
        arguments = arguments if isinstance(arguments, dict) else {}
        repo, role = arguments.get("repo"), arguments.get("role")
        issue, pull = arguments.get("issue"), arguments.get("pull")
        if not valid_repo(repo):
            return _error("invalid_repo")
        target = settings.JEEVES_IMPROVEMENT_GITHUB_REPO.strip()
        if (
            repo.lower() != target.lower()
            or repo.lower() != configured_repo(self.connection).lower()
        ):
            raise DispatchRefused("repo_not_allowed")
        if role not in ROLES:
            return _error("invalid_role")
        if not _number(issue, minimum=1):
            return _error("invalid_issue")
        if not _number(pull, minimum=1 if role == "review" else 0) or (role != "review" and pull):
            return _error("invalid_pull")
        if not self.connection.has_secret:
            raise DispatchRefused("config_invalid")
        try:
            token = self.connection.get_secret()
        except (SecretUnreadable, ImproperlyConfigured) as exc:
            raise DispatchRefused("config_invalid") from exc
        http = self.http or httpx.Client(timeout=settings.JEEVES_GITHUB_HTTP_TIMEOUT)
        try:
            response = http.post(
                f"{API}/repos/{repo}/actions/workflows/{WORKFLOW}/dispatches",
                json={
                    "ref": REF,
                    "inputs": {"role": role, "issue": str(issue), "pull": str(pull)},
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                },
            )
        except httpx.HTTPError:
            return _error("unreachable")
        if response.status_code in (401, 403):
            return _error("forbidden")
        if response.status_code == 404:
            return _error("not_found")
        if response.status_code != 200:
            return _error("http_error")
        try:
            data = response.json()
        except ValueError:
            return _error("bad_response")
        run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
        if not valid_run_id(run_id):
            return _error("bad_response")
        return ToolResult(
            is_error=False,
            texts=[f"{repo} {role} #{issue}: run {run_id}"],
            structured={
                "repo": repo,
                "role": role,
                "issue": issue,
                "pull": pull,
                "run_id": run_id,
                "url": run_url(repo, run_id),
            },
        )
