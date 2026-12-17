import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from jeeves.audit.models import AuditEntry
from jeeves.connections import oauth
from jeeves.connections.mcp_client import McpClient, McpError
from jeeves.connections.models import Connection, OAuthGrant

KEY = Fernet.generate_key().decode()
MCP = "https://kigis.example/mcp"
REDIRECT = "https://jeeves.example/verbindungen/oauth/callback/"


class FakeServer:
    """KiGis-like: protected resource metadata, AS metadata, DCR, token endpoint."""

    def __init__(self, **overrides):
        self.requests = []
        self.token_status = 200
        self.registrations = 0
        self.register_refusal = None
        self.as_meta = {
            "issuer": "https://kigis.example",
            "authorization_endpoint": "https://kigis.example/oauth/authorize/",
            "token_endpoint": "https://kigis.example/oauth/token/",
            "registration_endpoint": "https://kigis.example/oauth/register/",
            "code_challenge_methods_supported": ["S256"],
            **overrides,
        }

    def handler(self, request: httpx.Request):
        self.requests.append(request)
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(
                200,
                json={
                    "resource": MCP,
                    "authorization_servers": ["https://kigis.example"],
                    "scopes_supported": ["mcp"],
                },
            )
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=self.as_meta)
        if path == "/oauth/register/":
            if self.register_refusal:
                return httpx.Response(400, json=self.register_refusal)
            self.registrations += 1
            return httpx.Response(201, json={"client_id": f"client-{self.registrations}"})
        if path == "/oauth/token/":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            form = parse_qs(request.content.decode())
            n = len([r for r in self.requests if r.url.path == "/oauth/token/"])
            return httpx.Response(
                200,
                json={
                    "access_token": f"at-{n}",
                    "refresh_token": f"rt-{n}",
                    "expires_in": 3600,
                    "scope": "mcp",
                    "echo": {k: v[0] for k, v in form.items()},
                },
            )
        return httpx.Response(404)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def last_token_form(self):
        token = [r for r in self.requests if r.url.path == "/oauth/token/"][-1]
        return {k: v[0] for k, v in parse_qs(token.content.decode()).items()}


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class OAuthFlowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": MCP, "auth": "oauth"}
        )
        self.server = FakeServer()

    def login(self):
        url, pending = oauth.start(
            self.conn, redirect_uri=REDIRECT, by_user=self.user, http=self.server.client()
        )
        return url, pending

    def test_start_discovers_registers_and_builds_a_pkce_url(self):
        url, pending = self.login()
        parts = urlsplit(url)
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.assertEqual(parts.netloc + parts.path, "kigis.example/oauth/authorize/")
        self.assertEqual(params["client_id"], "client-1")
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertEqual(params["code_challenge"], oauth._challenge(pending.verifier))
        self.assertEqual(params["resource"], MCP)
        self.assertEqual(params["scope"], "mcp")
        self.assertEqual(params["state"], pending.state)
        registration = json.loads(
            [r for r in self.server.requests if r.url.path == "/oauth/register/"][0].content
        )
        self.assertEqual(registration["token_endpoint_auth_method"], "none")
        self.assertEqual(OAuthGrant.objects.get().status, OAuthGrant.Status.PENDING)

    def test_second_login_reuses_the_registered_client(self):
        self.login()
        self.login()
        self.assertEqual(self.server.registrations, 1)

    def test_finish_exchanges_the_code_with_verifier_and_resource(self):
        _, pending = self.login()
        grant = oauth.finish(
            pending.as_dict(),
            state=pending.state,
            code="c0de",
            by_user=self.user,
            http=self.server.client(),
        )
        form = self.server.last_token_form()
        self.assertEqual(form["grant_type"], "authorization_code")
        self.assertEqual(form["code_verifier"], pending.verifier)
        self.assertEqual(form["resource"], MCP)
        self.assertEqual(grant.status, OAuthGrant.Status.ACTIVE)
        self.assertEqual(grant.get_secrets()["access_token"], "at-1")
        self.assertNotIn("at-1", grant.secrets_encrypted)
        self.assertTrue(AuditEntry.objects.filter(action="connections.oauth_connected").exists())
        self.assertNotIn("at-1", json.dumps(list(AuditEntry.objects.values("details"))))

    def test_refused_registration_carries_the_servers_explanation(self):
        self.server.register_refusal = {
            "error": "invalid_redirect_uri",
            "error_description": "redirect_uris contains a URI\nthat is not allowed. " + "x" * 400,
        }
        with self.assertRaises(oauth.OAuthError) as ctx:
            self.login()
        self.assertEqual(ctx.exception.reason, "registration_400")
        detail = ctx.exception.detail
        self.assertTrue(
            detail.startswith("invalid_redirect_uri: redirect_uris contains a URI that")
        )
        self.assertNotIn("\n", detail)
        self.assertEqual(len(detail), oauth.DETAIL_MAX_LENGTH)

    def test_refusal_without_json_has_no_explanation(self):
        def handler(request):
            if request.url.path == "/oauth/register/":
                return httpx.Response(400, text="<html>Bad Request</html>")
            return self.server.handler(request)

        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.start(
                self.conn,
                redirect_uri=REDIRECT,
                by_user=self.user,
                http=httpx.Client(transport=httpx.MockTransport(handler)),
            )
        self.assertEqual((ctx.exception.reason, ctx.exception.detail), ("registration_400", ""))

    def test_refused_token_request_carries_the_explanation_but_audits_only_the_code(self):
        _, pending = self.login()
        self.server.token_status = 400
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.finish(
                pending.as_dict(),
                state=pending.state,
                code="c",
                by_user=self.user,
                http=self.server.client(),
            )
        self.assertEqual(ctx.exception.detail, "invalid_grant")
        entry = AuditEntry.objects.get(action="connections.oauth_connected")
        self.assertEqual(entry.details, {"error_type": "token_400"})

    def test_wrong_state_is_refused(self):
        _, pending = self.login()
        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.finish(pending.as_dict(), state="fremd", code="c", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "state_mismatch")
        with self.assertRaises(oauth.OAuthError):
            oauth.finish(None, state=pending.state, code="c", by_user=self.user)

    def connected(self):
        _, pending = self.login()
        return oauth.finish(
            pending.as_dict(),
            state=pending.state,
            code="c",
            by_user=self.user,
            http=self.server.client(),
        )

    def test_valid_token_is_returned_without_a_request(self):
        self.connected()
        before = len(self.server.requests)
        self.assertEqual(oauth.access_token(self.conn, http=self.server.client()), "at-1")
        self.assertEqual(len(self.server.requests), before)

    def test_token_is_refreshed_shortly_before_expiry(self):
        grant = self.connected()
        grant.expires_at = timezone.now() + timedelta(seconds=30)
        grant.save()
        self.assertEqual(oauth.access_token(self.conn, http=self.server.client()), "at-2")
        form = self.server.last_token_form()
        self.assertEqual((form["grant_type"], form["refresh_token"]), ("refresh_token", "rt-1"))
        self.assertEqual(OAuthGrant.objects.get().get_secrets()["refresh_token"], "rt-2")

    def test_failed_refresh_needs_a_new_login(self):
        grant = self.connected()
        grant.expires_at = timezone.now() - timedelta(seconds=1)
        grant.save()
        self.server.token_status = 400
        with self.assertRaises(oauth.OAuthError):
            oauth.access_token(self.conn, http=self.server.client())
        grant.refresh_from_db()
        self.assertEqual((grant.status, grant.error_type), ("needs_login", "token_400"))
        self.assertTrue(
            AuditEntry.objects.filter(action="connections.oauth_refresh_failed").exists()
        )
        with self.assertRaises(oauth.OAuthError):  # no retry loop: stays needs_login
            oauth.access_token(self.conn, http=self.server.client())

    def test_endpoints_must_use_https(self):
        self.server = FakeServer(token_endpoint="http://kigis.example/oauth/token/")
        with self.assertRaises(oauth.OAuthError) as ctx:
            self.login()
        self.assertEqual(ctx.exception.reason, "not_https")

    def test_server_without_pkce_s256_is_refused(self):
        self.server = FakeServer(code_challenge_methods_supported=["plain"])
        with self.assertRaises(oauth.OAuthError) as ctx:
            self.login()
        self.assertEqual(ctx.exception.reason, "no_pkce")

    def test_mcp_client_needs_a_login_first(self):
        with self.assertRaises(McpError) as ctx:
            McpClient.for_connection(self.conn)
        self.assertEqual(ctx.exception.error_type, "needs_login")

    def test_mcp_client_uses_the_oauth_token(self):
        self.connected()
        McpClient.for_connection(self.conn)  # builds the factory with a token, no error


HA = "https://home.example/api/webhook/mcp_abc/readonly/catalog/full"


class FixedClientServer(FakeServer):
    """ha-mcp in its legacy mode: no registration, a fixed client, metadata only through the
    401 challenge of the webhook (its suffix has no well-known path)."""

    def handler(self, request: httpx.Request):
        self.requests.append(request)
        path = request.url.path
        if path == "/api/webhook/mcp_abc/readonly/catalog/full":
            meta = "https://home.example/.well-known/oauth-protected-resource/api/webhook/mcp_abc"
            return httpx.Response(
                401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'}
            )
        if path == "/.well-known/oauth-protected-resource/api/webhook/mcp_abc":
            return httpx.Response(
                200,
                json={
                    "resource": "https://home.example/api/webhook/mcp_abc",
                    "authorization_servers": ["https://home.example"],
                },
            )
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": "https://home.example",
                    "authorization_endpoint": "https://home.example/authorize",
                    "token_endpoint": "https://home.example/token",
                },
            )
        if path == "/token":
            form = parse_qs(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "access_token": "at-ha",
                    "refresh_token": "rt-ha",
                    "expires_in": 3600,
                    "echo": {k: v[0] for k, v in form.items()},
                },
            )
        return httpx.Response(404)


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class FixedClientTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="Home Assistant",
            slug="homeassistant",
            kind="mcp",
            config={"url": HA, "auth": "oauth", "client_id": "ha-mcp-client"},
        )
        self.conn.set_secret("s3cret")
        self.conn.save()
        self.server = FixedClientServer()

    def test_a_fixed_client_logs_in_without_registration(self):
        url, pending = oauth.start(
            self.conn, redirect_uri=REDIRECT, by_user=self.user, http=self.server.client()
        )
        params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        self.assertTrue(url.startswith("https://home.example/authorize?"))
        self.assertEqual(params["client_id"], "ha-mcp-client")
        self.assertEqual(params["resource"], "https://home.example/api/webhook/mcp_abc")
        self.assertFalse([r for r in self.server.requests if "register" in r.url.path])
        oauth.finish(
            pending.as_dict(),
            state=pending.state,
            code="c0de",
            by_user=self.user,
            http=self.server.client(),
        )
        token = [r for r in self.server.requests if r.url.path == "/token"][-1]
        form = {k: v[0] for k, v in parse_qs(token.content.decode()).items()}
        self.assertEqual((form["client_id"], form["client_secret"]), ("ha-mcp-client", "s3cret"))
        self.assertEqual(oauth.access_token(self.conn), "at-ha")

    def test_challenge_metadata_on_another_host_is_ignored(self):
        def handler(request):
            if request.url.host == "home.example" and request.method == "POST":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Bearer resource_metadata="https://evil.example/m"'
                    },
                )
            if request.url.host == "evil.example":
                raise AssertionError("must not be called")
            return httpx.Response(404)

        with self.assertRaises(oauth.OAuthError) as ctx:
            oauth.discover(HA, httpx.Client(transport=httpx.MockTransport(handler)))
        self.assertEqual(ctx.exception.reason, "no_metadata")
