"""OAuth 2.1 for MCP connections (ADR 0032).

Follows the MCP authorization spec: discovery of the protected resource (RFC 9728) and its
authorization server (RFC 8414), dynamic client registration (RFC 7591) as a public client,
authorization code with PKCE S256, and the resource indicator (RFC 8707) on every request.
A server without dynamic registration that hands out a fixed client (e.g. the Home Assistant
integration ha-mcp in its ``legacy`` mode, ADR 0100) is used with ``config.client_id`` and the
connection's encrypted secret as the client secret; nothing is registered then.

- A person starts the login in the app (``start``); the callback (``finish``) checks the state
  and exchanges the code. Jeeves never sees the password.
- ``access_token`` returns a valid token and refreshes it shortly before expiry, under a row
  lock so two workers never refresh at once. A failed refresh sets ``needs_login``; nothing is
  retried in a loop.
- Every endpoint must use https, and the token endpoint must belong to the discovered issuer's
  metadata. Tokens are encrypted; the audit log records events, never tokens.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from .models import Connection, OAuthGrant

REFRESH_MARGIN = timedelta(seconds=120)


DETAIL_MAX_LENGTH = 300


class OAuthError(Exception):
    """`reason` is a short code (stored, audited); `detail` is the server's own explanation.

    `detail` is shown to the person who started the login, escaped like any text, and is
    never written to the audit log or a grant: it is text from a remote server.
    """

    def __init__(self, message: str, *, reason: str, detail: str = ""):
        super().__init__(message)
        self.reason = reason
        self.detail = detail


def describe_error(error, description) -> str:
    """An OAuth error code plus its description as one short, single-line text."""
    parts = [p for p in (error, description) if isinstance(p, str) and p.strip()]
    text = " ".join(": ".join(parts).split())
    if len(text) > DETAIL_MAX_LENGTH:
        text = text[: DETAIL_MAX_LENGTH - 1] + "…"
    return text


def _server_detail(response: httpx.Response) -> str:
    """The `error` / `error_description` of an OAuth error response (RFC 6749, RFC 7591)."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    return describe_error(body.get("error"), body.get("error_description"))


@dataclass(frozen=True)
class Pending:
    """What the app keeps in the session between redirect and callback."""

    connection_id: int
    state: str
    verifier: str
    redirect_uri: str

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def _https(url: str, what: str) -> str:
    if not isinstance(url, str) or not url.startswith("https://"):
        raise OAuthError(f"{what} must use https.", reason="not_https")
    return url


def _get_json(http: httpx.Client, url: str) -> dict | None:
    try:
        response = http.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise OAuthError("Server not reachable.", reason="unreachable") from exc
    if response.status_code != 200:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _well_known(base: str, name: str, path: str = "") -> list[str]:
    parts = urlsplit(base)
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    path = path or parts.path.rstrip("/")
    urls = [f"{root}/.well-known/{name}{path}"] if path else []
    return [*urls, f"{root}/.well-known/{name}"]


_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]+)"')


def _challenged_metadata(resource_url: str, http: httpx.Client) -> dict | None:
    """The protected resource metadata named in the resource's 401 challenge (RFC 9728 §5.1),
    for a resource whose URL does not map to a well-known path (e.g. a suffix like
    ``/readonly``). Only an https URL on the resource's own host is followed."""
    try:
        response = http.post(
            resource_url,
            json={"jsonrpc": "2.0", "id": 0, "method": "ping"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    except httpx.HTTPError:
        return None
    if response.status_code != 401:
        return None
    match = _RESOURCE_METADATA.search(response.headers.get("www-authenticate", ""))
    if not match:
        return None
    url = match.group(1)
    if not url.startswith("https://") or _origin(url) != _origin(resource_url):
        return None
    return _get_json(http, url)


def discover(resource_url: str, http: httpx.Client) -> dict:
    """Find the authorization server of an MCP resource and read its metadata."""
    _https(resource_url, "MCP URL")
    resource_meta = None
    for url in _well_known(resource_url, "oauth-protected-resource"):
        resource_meta = _get_json(http, url)
        if resource_meta:
            break
    if not resource_meta:
        resource_meta = _challenged_metadata(resource_url, http)
    issuers = (resource_meta or {}).get("authorization_servers") or []
    issuer = _https(issuers[0] if issuers else _origin(resource_url), "Authorization server")
    server_meta = None
    issuer_path = urlsplit(issuer).path.rstrip("/")
    for name in ("oauth-authorization-server", "openid-configuration"):
        for url in _well_known(issuer, name, issuer_path):
            server_meta = _get_json(http, url)
            if server_meta:
                break
        if server_meta:
            break
    if not server_meta:
        raise OAuthError("No authorization server metadata.", reason="no_metadata")
    for key in ("authorization_endpoint", "token_endpoint"):
        _https(server_meta.get(key), key)
    if "S256" not in (server_meta.get("code_challenge_methods_supported") or ["S256"]):
        raise OAuthError("Server does not support PKCE S256.", reason="no_pkce")
    scopes = (resource_meta or {}).get("scopes_supported") or []
    return {
        "issuer": server_meta.get("issuer") or issuer,
        "authorization_endpoint": server_meta["authorization_endpoint"],
        "token_endpoint": server_meta["token_endpoint"],
        "registration_endpoint": server_meta.get("registration_endpoint", ""),
        "resource": (resource_meta or {}).get("resource") or resource_url,
        "scope": " ".join(scopes),
    }


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def _register(meta: dict, redirect_uri: str, http: httpx.Client) -> dict:
    if not meta["registration_endpoint"]:
        raise OAuthError("Server offers no client registration.", reason="no_registration")
    _https(meta["registration_endpoint"], "registration_endpoint")
    payload = {
        "client_name": "Jeeves",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if meta["scope"]:
        payload["scope"] = meta["scope"]
    try:
        response = http.post(meta["registration_endpoint"], json=payload)
    except httpx.HTTPError as exc:
        raise OAuthError("Registration failed.", reason="unreachable") from exc
    if response.status_code not in (200, 201):
        raise OAuthError(
            "Registration refused.",
            reason=f"registration_{response.status_code}",
            detail=_server_detail(response),
        )
    body = response.json()
    if not body.get("client_id"):
        raise OAuthError("Registration returned no client id.", reason="registration_invalid")
    return body


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def start(connection: Connection, *, redirect_uri: str, by_user, http=None):
    """Discover, register if needed and return ``(authorize_url, Pending)``."""
    if connection.kind != Connection.Kind.MCP:
        raise OAuthError("OAuth is only for MCP connections.", reason="wrong_kind")
    http = http or httpx.Client(timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT)
    meta = discover(str((connection.config or {}).get("url", "")), http)
    grant, _ = OAuthGrant.objects.get_or_create(connection=connection)
    stored = grant.get_secrets()
    fixed_client = (connection.config or {}).get("client_id")
    if fixed_client:
        # A client the server issued (no registration): its secret is the connection secret.
        if not isinstance(fixed_client, str) or len(fixed_client) > 200:
            raise OAuthError("Invalid 'client_id' in config.", reason="not_configured")
        client_id, client_secret = fixed_client, connection.get_secret()
    elif (
        grant.client_id
        and grant.issuer == meta["issuer"]
        and stored.get("redirect_uri") == redirect_uri
    ):
        client_id, client_secret = grant.client_id, stored.get("client_secret", "")
    else:
        registration = _register(meta, redirect_uri, http)
        client_id = registration["client_id"]
        client_secret = registration.get("client_secret", "")
    grant.issuer, grant.client_id, grant.scope = meta["issuer"], client_id, meta["scope"]
    grant.set_secrets(
        {
            **stored,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "token_endpoint": meta["token_endpoint"],
            "resource": meta["resource"],
        }
    )
    if grant.status != OAuthGrant.Status.ACTIVE:
        grant.status = OAuthGrant.Status.PENDING
    grant.save()
    pending = Pending(
        connection_id=connection.pk,
        state=secrets.token_urlsafe(32),
        verifier=secrets.token_urlsafe(64),
        redirect_uri=redirect_uri,
    )
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": pending.state,
        "code_challenge": _challenge(pending.verifier),
        "code_challenge_method": "S256",
        "resource": meta["resource"],
    }
    if meta["scope"]:
        params["scope"] = meta["scope"]
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    audit.record(
        action="connections.oauth_started",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=connection.urn,
    )
    return f"{meta['authorization_endpoint']}{sep}{urlencode(params)}", pending


def _token_request(grant: OAuthGrant, data: dict, http: httpx.Client) -> dict:
    stored = grant.get_secrets()
    data = {**data, "client_id": grant.client_id, "resource": stored["resource"]}
    if stored.get("client_secret"):
        data["client_secret"] = stored["client_secret"]
    try:
        response = http.post(
            _https(stored["token_endpoint"], "token_endpoint"),
            data=data,
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        raise OAuthError("Token endpoint not reachable.", reason="unreachable") from exc
    if response.status_code != 200:
        raise OAuthError(
            "Token request refused.",
            reason=f"token_{response.status_code}",
            detail=_server_detail(response),
        )
    body = response.json()
    if not body.get("access_token"):
        raise OAuthError("No access token in response.", reason="token_invalid")
    return body


def _store_tokens(grant: OAuthGrant, body: dict) -> None:
    stored = grant.get_secrets()
    stored["access_token"] = body["access_token"]
    if body.get("refresh_token"):
        stored["refresh_token"] = body["refresh_token"]
    grant.set_secrets(stored)
    expires_in = int(body.get("expires_in") or 3600)
    grant.expires_at = timezone.now() + timedelta(seconds=expires_in)
    grant.scope = body.get("scope") or grant.scope
    grant.status, grant.error_type = OAuthGrant.Status.ACTIVE, ""
    grant.save()


def finish(pending: dict | None, *, state: str, code: str, by_user, http=None) -> OAuthGrant:
    """The callback: check the state, exchange the code, store the tokens."""
    if not pending or not state or not secrets.compare_digest(str(pending.get("state")), state):
        raise OAuthError("State does not match.", reason="state_mismatch")
    grant = OAuthGrant.objects.select_related("connection").get(
        connection_id=pending["connection_id"]
    )
    http = http or httpx.Client(timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT)
    try:
        body = _token_request(
            grant,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": pending["redirect_uri"],
                "code_verifier": pending["verifier"],
            },
            http,
        )
    except OAuthError as exc:
        grant.status, grant.error_type = OAuthGrant.Status.NEEDS_LOGIN, exc.reason
        grant.save()
        audit.record(
            action="connections.oauth_connected",
            actor_user=by_user,
            on_behalf_of=by_user,
            object_urn=grant.connection.urn,
            outcome=AuditEntry.Outcome.FAILED,
            details={"error_type": exc.reason},
        )
        raise
    _store_tokens(grant, body)
    audit.record(
        action="connections.oauth_connected",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=grant.connection.urn,
    )
    return grant


def access_token(connection: Connection, *, http=None) -> str:
    """A valid access token for the connection, refreshed if it expires soon."""
    with transaction.atomic():
        grant = OAuthGrant.objects.select_for_update().filter(connection=connection).first()
        if grant is None or grant.status != OAuthGrant.Status.ACTIVE:
            raise OAuthError("Connection needs a login.", reason="needs_login")
        stored = grant.get_secrets()
        if grant.expires_at and grant.expires_at - REFRESH_MARGIN > timezone.now():
            return stored["access_token"]
        if not stored.get("refresh_token"):
            grant.status, grant.error_type = OAuthGrant.Status.NEEDS_LOGIN, "expired"
            grant.save()
            raise OAuthError("Token expired and no refresh token.", reason="needs_login")
        http = http or httpx.Client(timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT)
        try:
            body = _token_request(
                grant,
                {"grant_type": "refresh_token", "refresh_token": stored["refresh_token"]},
                http,
            )
        except OAuthError as exc:
            grant.status, grant.error_type = OAuthGrant.Status.NEEDS_LOGIN, exc.reason
            grant.save()
            failed = exc
        else:
            _store_tokens(grant, body)
            return body["access_token"]
    from jeeves.core.principal import principal

    audit.record(
        action="connections.oauth_refresh_failed",
        on_behalf_of=principal(),
        object_urn=connection.urn,
        outcome=AuditEntry.Outcome.FAILED,
        details={"error_type": failed.reason},
    )
    raise OAuthError("Refresh failed; a new login is needed.", reason="needs_login")
