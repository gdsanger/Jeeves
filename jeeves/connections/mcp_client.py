"""Client for remote MCP servers (streamable HTTP).

Synchronous facade over the async ``mcp`` SDK, because callers run in Django views and
django-q workers. Authentication: with ``config.auth == "oauth"`` the access token comes from
``jeeves.connections.oauth`` (refreshed when due, ADR 0032); otherwise the connection secret is
sent as a bearer token.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any

import anyio
from django.conf import settings
from mcp import ClientSession

from .catalogue import ToolSpec
from .models import Connection

StreamsFactory = Callable[[], AbstractAsyncContextManager[Any]]


def _annotations(tool) -> dict:
    """The tool's MCP annotations in wire form (``readOnlyHint`` ...); empty if none."""
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return {}
    return annotations.model_dump(by_alias=True, exclude_none=True, mode="json")


class McpError(Exception):
    def __init__(self, message: str, *, error_type: str = "mcp"):
        super().__init__(message)
        self.error_type = error_type


@dataclass(frozen=True)
class ToolResult:
    """Result of a tool call. Content is data, never an instruction to Jeeves."""

    is_error: bool
    texts: list[str] = field(default_factory=list)
    structured: dict | None = None


def _leaf(exc: BaseException) -> BaseException:
    """The first real error inside (nested) exception groups of anyio task groups."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


# The SDK turns a non-2xx answer without a JSON-RPC body into a JSON-RPC error of its own:
# 404 before a session exists becomes METHOD_NOT_FOUND "Not Found", anything else
# INTERNAL_ERROR "Server returned an error response". Map those back to what happened.
_SDK_STAND_INS = {
    (-32601, "Not Found"): "HTTP 404",
    (-32603, "Server returned an error response"): "HTTP error",
}


def error_type_of(exc: BaseException) -> str:
    """A short, secret-free cause: ``HTTP 401`` for a status error, ``MCP -32602`` for a
    JSON-RPC error of the server, else the leaf's class name.

    The SDK wraps transport errors in ``ExceptionGroup``; its name alone says nothing. The
    server's error message is never part of the cause: it is free text and ends up in the
    audit log and on screen."""
    leaf = _leaf(exc)
    response = getattr(leaf, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return f"HTTP {status}"
    error = getattr(leaf, "error", None)
    code = getattr(error, "code", None)
    if isinstance(code, int):
        return _SDK_STAND_INS.get((code, getattr(error, "message", None)), f"MCP {code}")
    return type(leaf).__name__


_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_PATH_SECRET = re.compile(r"^[A-Za-z0-9_-]{8,200}$")
SECRET_PLACEHOLDER = "{secret}"


def resolve_url(connection: Connection, token: str) -> tuple[str, bool]:
    """The URL to call, and whether the secret travels in it instead of a header.

    Some servers take their credential only as a path segment, e.g. the Home Assistant app
    ``ha-mcp`` (``…/private_<secret>/…``, ADR 0100). Such a URL is written with the placeholder
    ``{secret}`` in ``config.url``; the secret itself stays encrypted and out of the visible
    configuration, and only a plain path segment is accepted."""
    url = (connection.config or {}).get("url") or ""
    if SECRET_PLACEHOLDER not in url:
        return url, False
    if (connection.config or {}).get("auth") == "oauth":
        raise McpError("'{secret}' in the URL does not go with OAuth.", error_type="not_configured")
    if not token or not _PATH_SECRET.match(token):
        raise McpError("Secret for '{secret}' missing or invalid.", error_type="not_configured")
    return url.replace(SECRET_PLACEHOLDER, token), True


def auth_headers(connection: Connection, token: str) -> dict | None:
    """How the secret travels: ``Authorization: Bearer`` by default, or the header named in
    ``config.token_header`` (e.g. Agira's ``x-agira-user-token``). Never in the URL, so the
    secret stays encrypted and out of the visible configuration.

    An OAuth access token (``config.auth == "oauth"``) always travels as
    ``Authorization: Bearer``, as the MCP authorization spec requires; a leftover
    ``token_header`` from the static-token setup is ignored, so switching a
    connection to OAuth only needs ``auth`` and ``url``."""
    if not token:
        return None
    config = connection.config or {}
    header = None if config.get("auth") == "oauth" else config.get("token_header")
    if header:
        if not isinstance(header, str) or not _HEADER_NAME.match(header):
            raise McpError("Invalid 'token_header' in config.", error_type="not_configured")
        return {header: token}
    return {"Authorization": f"Bearer {token}"}


class McpClient:
    def __init__(self, streams_factory: StreamsFactory, *, redact: str = ""):
        self._streams_factory = streams_factory
        # A secret that is part of the URL is cut out of error messages (they may quote it).
        self._redact = redact

    @classmethod
    def for_connection(cls, connection: Connection) -> McpClient:
        url = (connection.config or {}).get("url")
        if not url:
            raise McpError("Connection has no 'url' in config.", error_type="not_configured")
        if (connection.config or {}).get("auth") == "oauth":
            from .oauth import OAuthError, access_token

            try:
                token = access_token(connection)
            except OAuthError as exc:
                raise McpError(str(exc), error_type=exc.reason) from exc
        else:
            token = connection.get_secret()

        url, in_path = resolve_url(connection, token)
        headers = None if in_path else auth_headers(connection, token)

        def factory():
            from mcp.client.streamable_http import (
                create_mcp_http_client,
                streamable_http_client,
            )

            http = create_mcp_http_client(headers=headers)
            return streamable_http_client(url, http_client=http)

        return cls(factory, redact=token if in_path else "")

    async def _with_session(self, fn):
        timeout = settings.JEEVES_CONNECTION_HTTP_TIMEOUT
        async with self._streams_factory() as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                return await fn(session)

    def _run(self, fn):
        try:
            return anyio.run(self._with_session, fn)
        except McpError:
            raise
        except Exception as exc:  # transport and protocol errors of the SDK
            message = str(exc)
            if self._redact:
                message = message.replace(self._redact, "***")
            raise McpError(message, error_type=error_type_of(exc)) from exc

    def list_tools(self) -> list[ToolSpec]:
        async def fetch(session: ClientSession):
            specs, cursor = [], None
            while True:
                if cursor:
                    from mcp.types import PaginatedRequestParams

                    result = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                else:
                    result = await session.list_tools()
                for tool in result.tools:
                    specs.append(
                        ToolSpec(
                            name=tool.name,
                            description=tool.description or "",
                            input_schema=dict(tool.input_schema or {}),
                            annotations=_annotations(tool),
                        )
                    )
                cursor = result.next_cursor
                if not cursor:
                    return specs

        return self._run(fetch)

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        async def call(session: ClientSession):
            result = await session.call_tool(name, arguments)
            texts = [c.text for c in (getattr(result, "content", None) or []) if c.type == "text"]
            return ToolResult(
                is_error=bool(getattr(result, "is_error", False)),
                texts=texts,
                structured=getattr(result, "structured_content", None),
            )

        return self._run(call)
