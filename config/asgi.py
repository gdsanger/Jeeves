"""ASGI entry point: Django and the Jeeves MCP server (ADR 0033) in one process.

``/mcp`` and the protected resource metadata (``/.well-known/oauth-protected-resource…``) go to
the MCP server, everything else to Django. Lifespan events go to the MCP server, which starts
and stops its session manager with them.
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

django_app = get_asgi_application()

from jeeves.mcp_server.server import build_app  # noqa: E402  (needs Django set up)

MCP_PATHS = ("/mcp", "/.well-known/oauth-protected-resource")


def is_mcp_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in MCP_PATHS)


def build_application(mcp_app):
    async def application(scope, receive, send):
        if scope["type"] == "lifespan" or is_mcp_path(scope.get("path", "")):
            await mcp_app(scope, receive, send)
        else:
            await django_app(scope, receive, send)

    return application


application = build_application(build_app())
