"""The gate for every tool call (ADR 0018).

Checks, in this order: connection active, tool known and classified, daily write limit. Write
calls are executed at most once: no retry here or in the client. Targets are the caller's
business: arguments listed in ``Tool.target_args`` must come from inputs, rules or fixed values,
never from model output (enforced where proposals are built, see CLAUDE.md).
"""

from __future__ import annotations

import time
from datetime import datetime
from datetime import time as dtime

from django.db import transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from . import github_actions
from .mcp_client import McpClient, McpError, ToolResult
from .models import Connection, Tool, ToolInvocation


class ToolRefused(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def writes_today(connection: Connection) -> int:
    """Write attempts since local midnight (Europe/Berlin). Failed attempts count too."""
    start = timezone.make_aware(
        datetime.combine(timezone.localdate(), dtime.min), timezone.get_current_timezone()
    )
    return (
        ToolInvocation.objects.filter(connection=connection, is_write=True, created_at__gte=start)
        .exclude(status=ToolInvocation.Status.REFUSED)
        .count()
    )


def limit_reached(connection: Connection) -> bool:
    """The daily write limit is used up: the next write call through it would be refused."""
    return writes_today(connection) >= connection.daily_write_limit


def _refuse(connection, tool_name, tool, reason, on_behalf_of, is_write=False):
    ToolInvocation.objects.create(
        connection=connection,
        tool=tool,
        tool_name=tool_name,
        is_write=is_write,
        status=ToolInvocation.Status.REFUSED,
        error_type=reason,
        on_behalf_of=on_behalf_of,
    )
    audit.record(
        action="connections.tool_refused",
        on_behalf_of=on_behalf_of,
        outcome=AuditEntry.Outcome.FAILED,
        object_urn=tool.urn if tool else connection.urn,
        details={"tool": tool_name, "reason": reason},
    )
    raise ToolRefused(f"Tool {tool_name!r} refused: {reason}.", reason=reason)


def call_tool(
    connection: Connection,
    tool_name: str,
    arguments: dict,
    *,
    on_behalf_of,
    client: McpClient | None = None,
) -> ToolResult:
    reason, invocation, is_write = "", None, False
    with transaction.atomic():
        # Lock the connection row so concurrent writes cannot overrun the daily limit.
        connection = Connection.objects.select_for_update().get(pk=connection.pk)
        tool = Tool.objects.filter(connection=connection, name=tool_name).first()
        if not connection.enabled:
            reason = "connection_disabled"
        elif tool is None:
            reason = "unknown_tool"
        elif not tool.is_callable:
            reason = "removed" if tool.removed_at else tool.classification
        elif (
            connection.kind == Connection.Kind.GITHUB_ACTIONS
            and tool_name == github_actions.TOOL
            and tool.classification != Tool.Classification.WRITE
        ):
            reason = "write_classification_required"
        else:
            is_write = tool.classification == Tool.Classification.WRITE
            if is_write and writes_today(connection) >= connection.daily_write_limit:
                reason = "daily_write_limit"
        if not reason:
            invocation = ToolInvocation.objects.create(
                connection=connection,
                tool=tool,
                tool_name=tool_name,
                is_write=is_write,
                status=ToolInvocation.Status.ERROR,  # until the call returns
                error_type="pending",
                on_behalf_of=on_behalf_of,
            )
    if reason:
        # Outside the transaction, so the refusal itself is recorded.
        _refuse(connection, tool_name, tool, reason, on_behalf_of, is_write)

    started = time.monotonic()
    client = client or client_for(connection)
    error_type = ""
    try:
        result = client.call_tool(tool_name, arguments)
    except github_actions.DispatchRefused as exc:
        invocation.status = ToolInvocation.Status.REFUSED
        invocation.error_type = "agent_configuration"
        invocation.save(update_fields=["status", "error_type"])
        audit.record(
            action="connections.tool_refused",
            on_behalf_of=on_behalf_of,
            outcome=AuditEntry.Outcome.FAILED,
            object_urn=tool.urn,
            details={"tool": tool_name, "reason": invocation.error_type},
        )
        raise ToolRefused(
            "GitHub Actions configuration refused.", reason=invocation.error_type
        ) from exc
    except McpError as exc:
        result, error_type = None, exc.error_type
    else:
        if result.is_error:
            error_type = "tool_error"

    invocation.status = ToolInvocation.Status.ERROR if error_type else ToolInvocation.Status.OK
    invocation.error_type = error_type
    invocation.duration_ms = int((time.monotonic() - started) * 1000)
    invocation.save(update_fields=["status", "error_type", "duration_ms"])
    audit.record(
        action="connections.tool_called",
        on_behalf_of=on_behalf_of,
        outcome=AuditEntry.Outcome.FAILED if error_type else AuditEntry.Outcome.OK,
        object_urn=tool.urn,
        details={"write": is_write, "error_type": error_type},
    )
    if result is None:
        raise McpError(f"Tool {tool_name!r} failed.", error_type=error_type)
    return result


def client_for(connection: Connection):
    """The tool client of a connection: MCP, or Jeeves' built-in Microsoft 365, web or GitHub
    issue tools."""
    if connection.kind == Connection.Kind.M365:
        from .m365_tools import M365Tools

        return M365Tools(connection)
    if connection.kind == Connection.Kind.WEB:
        from .web import WebTools

        return WebTools(connection)
    if connection.kind == Connection.Kind.GITHUB_ISSUES:
        from .github_issues import GitHubIssueTools

        return GitHubIssueTools(connection)
    if connection.kind == Connection.Kind.GITHUB_ACTIONS:
        return github_actions.GitHubActionTools(connection)
    return McpClient.for_connection(connection)


def sync_connection_tools(connection: Connection, *, on_behalf_of, client=None):
    """Fetch the tool list of a connection and update the catalogue.

    Built-in Microsoft 365 and GitHub issue tools come with their target arguments preset
    (ADR 0035, ADR 0106); they are still blocked until a person classifies them."""
    from .catalogue import sync_tools

    client = client or client_for(connection)
    report = sync_tools(connection, client.list_tools(), on_behalf_of=on_behalf_of)
    preset: dict = {}
    if connection.kind == Connection.Kind.M365:
        from .m365_tools import TARGET_ARGS as preset
    elif connection.kind == Connection.Kind.GITHUB_ISSUES:
        from .github_issues import TARGET_ARGS as preset
    elif connection.kind == Connection.Kind.GITHUB_ACTIONS:
        from .github_actions import TARGET_ARGS as preset
    for tool in Tool.objects.filter(connection=connection, name__in=list(preset)):
        if tool.target_args != preset[tool.name]:
            tool.target_args = preset[tool.name]
            tool.save(update_fields=["target_args"])
    return report
