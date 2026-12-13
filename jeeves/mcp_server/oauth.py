"""OAuth 2.1 for the Jeeves MCP server (ADR 0033).

Jeeves is authorization server (django-oauth-toolkit) and resource server. Logging in to
authorize uses the normal Jeeves login. Tokens are checked by ``JeevesTokenVerifier`` for the
MCP SDK: valid, scope ``jeeves``, audience = our MCP resource, active user.
"""

from __future__ import annotations

import hashlib
import json

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections
from mcp.server.auth.provider import AccessToken as McpAccessToken
from oauth2_provider.models import get_access_token_model


class AllowedRedirectUris:
    """Dynamic client registration only for allow-listed redirect URIs (e.g. Claude).

    Registration itself is open (Claude registers without a prior token); a request with any
    redirect URI that is not allow-listed is refused.
    """

    def has_permission(self, request) -> bool:
        try:
            data = json.loads(request.body or b"{}")
        except (ValueError, UnicodeDecodeError):
            return False
        uris = data.get("redirect_uris") if isinstance(data, dict) else None
        if not isinstance(uris, list) or not uris:
            return False
        allowed = set(settings.MCP_ALLOWED_REDIRECT_URIS)
        return all(isinstance(uri, str) and uri in allowed for uri in uris)


def check_token(token: str) -> McpAccessToken | None:
    """A valid access token → MCP access token with the user id as ``subject``, else None."""
    checksum = hashlib.sha256(token.encode("utf-8")).hexdigest()
    access = (
        get_access_token_model()
        .objects.select_related("user", "application")
        .filter(token_checksum=checksum)
        .first()
    )
    if access is None or not access.is_valid([settings.MCP_SCOPE]):
        return None
    if access.user is None or not access.user.is_active:
        return None
    if not access.allows_audience(settings.MCP_RESOURCE_URL):
        return None
    return McpAccessToken(
        token=token,
        client_id=access.application.client_id if access.application else "",
        scopes=access.scope.split(),
        expires_at=int(access.expires.timestamp()),
        resource=settings.MCP_RESOURCE_URL,
        subject=str(access.user_id),
    )


def _check_with_connection(token: str):
    close_old_connections()
    try:
        return check_token(token)
    finally:
        close_old_connections()


class JeevesTokenVerifier:
    async def verify_token(self, token: str) -> McpAccessToken | None:
        return await sync_to_async(_check_with_connection)(token)
