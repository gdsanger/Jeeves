from datetime import UTC

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from mcp.client._memory import InMemoryTransport
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from jeeves.audit.models import AuditEntry
from jeeves.connections import m365
from jeeves.connections.catalogue import (
    SUGGESTED,
    ToolSpec,
    classify_tool,
    classify_tools,
    suggest_classification,
    sync_tools,
)
from jeeves.connections.mcp_client import McpClient, McpError, ToolResult
from jeeves.connections.models import Connection, Mailbox, Tool, ToolInvocation
from jeeves.connections.tools import ToolRefused, call_tool, sync_connection_tools

KEY = Fernet.generate_key().decode()
SCHEMA = {"type": "object", "properties": {"project": {"type": "string"}}}


class FakeClient:
    def __init__(self, result=None, error=None):
        self.result = result or ToolResult(is_error=False, texts=["ok"])
        self.error = error
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return self.result


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="Agira", slug="agira", kind=Connection.Kind.MCP, config={"url": "https://x/mcp"}
        )


class SecretTests(Base):
    def test_secret_is_stored_encrypted(self):
        self.conn.set_secret("token-123")
        self.conn.save()
        self.conn.refresh_from_db()
        self.assertNotIn("token-123", self.conn.secret_encrypted)
        self.assertEqual(self.conn.get_secret(), "token-123")


class CatalogueTests(Base):
    def test_new_tools_start_unclassified(self):
        report = sync_tools(
            self.conn, [ToolSpec("list_items", "Liste", SCHEMA)], on_behalf_of=self.user
        )
        self.assertEqual(report.new, ["list_items"])
        tool = Tool.objects.get()
        self.assertEqual(tool.classification, Tool.Classification.UNCLASSIFIED)
        self.assertFalse(tool.is_callable)
        self.assertTrue(AuditEntry.objects.filter(action="connections.tools_synced").exists())

    def test_changed_description_resets_classification(self):
        sync_tools(self.conn, [ToolSpec("t", "alt", SCHEMA)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "read", by_user=self.user)
        sync_tools(self.conn, [ToolSpec("t", "alt", SCHEMA)], on_behalf_of=self.user)
        self.assertEqual(Tool.objects.get().classification, "read")
        report = sync_tools(self.conn, [ToolSpec("t", "neu", SCHEMA)], on_behalf_of=self.user)
        self.assertEqual(report.changed, ["t"])
        self.assertEqual(Tool.objects.get().classification, "unclassified")

    def test_missing_tool_is_marked_removed_and_reappearing_is_reblocked(self):
        sync_tools(self.conn, [ToolSpec("t", "", SCHEMA)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "read", by_user=self.user)
        report = sync_tools(self.conn, [], on_behalf_of=self.user)
        self.assertEqual(report.removed, ["t"])
        self.assertFalse(Tool.objects.get().is_callable)
        sync_tools(self.conn, [ToolSpec("t", "", SCHEMA)], on_behalf_of=self.user)
        self.assertEqual(Tool.objects.get().classification, "unclassified")

    def test_target_args_must_exist_in_schema(self):
        sync_tools(self.conn, [ToolSpec("t", "", SCHEMA)], on_behalf_of=self.user)
        tool = Tool.objects.get()
        with self.assertRaises(ValueError):
            classify_tool(tool, "write", by_user=self.user, target_args=["recipient"])
        classify_tool(tool, "write", by_user=self.user, target_args=["project"])
        self.assertEqual(Tool.objects.get().target_args, ["project"])


class GateTests(Base):
    def tool(self, classification):
        sync_tools(self.conn, [ToolSpec("t", "", SCHEMA)], on_behalf_of=self.user)
        return classify_tool(Tool.objects.get(), classification, by_user=self.user)

    def test_unclassified_and_blocked_tools_are_refused(self):
        sync_tools(self.conn, [ToolSpec("t", "", SCHEMA)], on_behalf_of=self.user)
        client = FakeClient()
        with self.assertRaises(ToolRefused) as ctx:
            call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=client)
        self.assertEqual(ctx.exception.reason, "unclassified")
        classify_tool(Tool.objects.get(), "blocked", by_user=self.user)
        with self.assertRaises(ToolRefused):
            call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=client)
        self.assertEqual(client.calls, [])
        # Refusals are recorded even though the call raised.
        self.assertEqual(ToolInvocation.objects.filter(status="refused").count(), 2)
        self.assertEqual(AuditEntry.objects.filter(action="connections.tool_refused").count(), 2)

    def test_unknown_tool_and_disabled_connection_are_refused(self):
        with self.assertRaises(ToolRefused):
            call_tool(self.conn, "nope", {}, on_behalf_of=self.user, client=FakeClient())
        self.tool("read")
        self.conn.enabled = False
        self.conn.save()
        with self.assertRaises(ToolRefused) as ctx:
            call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=FakeClient())
        self.assertEqual(ctx.exception.reason, "connection_disabled")

    def test_read_tool_is_called_and_recorded(self):
        self.tool("read")
        client = FakeClient()
        result = call_tool(self.conn, "t", {"project": "x"}, on_behalf_of=self.user, client=client)
        self.assertEqual(result.texts, ["ok"])
        self.assertEqual(client.calls, [("t", {"project": "x"})])
        inv = ToolInvocation.objects.get()
        self.assertEqual((inv.status, inv.is_write), ("ok", False))

    def test_daily_write_limit_counts_failed_attempts(self):
        self.tool("write")
        self.conn.daily_write_limit = 2
        self.conn.save()
        call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=FakeClient())
        with self.assertRaises(McpError):
            call_tool(
                self.conn, "t", {}, on_behalf_of=self.user, client=FakeClient(error=McpError("x"))
            )
        client = FakeClient()
        with self.assertRaises(ToolRefused) as ctx:
            call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=client)
        self.assertEqual(ctx.exception.reason, "daily_write_limit")
        self.assertEqual(client.calls, [])

    def test_tool_error_result_is_recorded_as_error(self):
        self.tool("read")
        client = FakeClient(result=ToolResult(is_error=True, texts=["kaputt"]))
        result = call_tool(self.conn, "t", {}, on_behalf_of=self.user, client=client)
        self.assertTrue(result.is_error)
        self.assertEqual(ToolInvocation.objects.get().error_type, "tool_error")


def demo_server():
    server = MCPServer("demo")

    @server.tool(description="Echo a project name")
    def echo(project: str) -> str:
        return f"Projekt {project}"

    @server.tool(
        description="Delete a project",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
    )
    def drop(project: str) -> str:
        return "weg"

    return server


class McpClientTests(Base):
    def mcp(self):
        return McpClient(lambda: InMemoryTransport(demo_server()))

    def test_list_tools_returns_specs(self):
        specs = self.mcp().list_tools()
        self.assertEqual([s.name for s in specs], ["echo", "drop"])
        self.assertIn("project", specs[0].input_schema["properties"])
        self.assertEqual(specs[0].annotations, {})
        self.assertEqual(specs[1].annotations, {"readOnlyHint": False, "destructiveHint": True})

    def test_call_tool_returns_text(self):
        result = self.mcp().call_tool("echo", {"project": "Jeeves"})
        self.assertFalse(result.is_error)
        self.assertIn("Projekt Jeeves", result.texts)

    def test_sync_and_gated_call_end_to_end(self):
        client = self.mcp()
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=client)
        classify_tool(Tool.objects.get(name="echo"), "read", by_user=self.user)
        result = call_tool(
            self.conn, "echo", {"project": "A"}, on_behalf_of=self.user, client=client
        )
        self.assertIn("Projekt A", result.texts)

    def test_secret_goes_into_bearer_or_configured_header(self):
        from jeeves.connections.mcp_client import auth_headers

        self.assertEqual(auth_headers(self.conn, "s3"), {"Authorization": "Bearer s3"})
        self.assertIsNone(auth_headers(self.conn, ""))
        self.conn.config = {"url": "https://x/mcp/", "token_header": "x-agira-user-token"}
        self.assertEqual(auth_headers(self.conn, "s3"), {"x-agira-user-token": "s3"})
        # OAuth tokens always go as Bearer, even with a leftover token_header.
        self.conn.config = {
            "url": "https://x/oauth/mcp",
            "auth": "oauth",
            "token_header": "x-agira-user-token",
        }
        self.assertEqual(auth_headers(self.conn, "at"), {"Authorization": "Bearer at"})
        self.conn.config = {"url": "https://x/mcp/", "token_header": "x-agira-user-token"}
        self.conn.config["token_header"] = "bad header\r\n"
        with self.assertRaises(McpError):
            auth_headers(self.conn, "s3")

    def test_error_type_names_the_cause_inside_exception_groups(self):
        from jeeves.connections.mcp_client import error_type_of

        request = httpx.Request("POST", "https://agira.example.com/mcp/")
        status = httpx.HTTPStatusError(
            "421", request=request, response=httpx.Response(421, request=request)
        )
        self.assertEqual(
            error_type_of(ExceptionGroup("g", [ExceptionGroup("h", [status])])), "HTTP 421"
        )
        connect = httpx.ConnectError("refused", request=request)
        self.assertEqual(error_type_of(ExceptionGroup("g", [connect])), "ConnectError")
        self.assertEqual(error_type_of(ValueError("x")), "ValueError")

    def test_error_type_of_sdk_json_rpc_errors(self):
        from mcp.shared.exceptions import MCPError

        from jeeves.connections.mcp_client import error_type_of

        # What the SDK makes of a plain 404 page (e.g. a web app without the MCP route).
        self.assertEqual(error_type_of(MCPError(-32601, "Not Found")), "HTTP 404")
        self.assertEqual(
            error_type_of(
                ExceptionGroup("g", [MCPError(-32603, "Server returned an error response")])
            ),
            "HTTP error",
        )
        # A real JSON-RPC error of the server: the code, never its free-text message.
        self.assertEqual(error_type_of(MCPError(-32602, "secret detail")), "MCP -32602")

    def test_connection_without_url_is_rejected(self):
        self.conn.config = {}
        with self.assertRaises(McpError):
            McpClient.for_connection(self.conn)


class GraphStub:
    """httpx MockTransport serving token and delta pages."""

    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        key = str(request.url).split("?")[0]
        status, body = self.pages[key]
        return httpx.Response(status, json=body)


DELTA = "https://graph.microsoft.com/v1.0/users/ca@example.org/mailFolders/inbox/messages/delta"


class M365Tests(Base):
    def setUp(self):
        super().setUp()
        self.m365 = Connection.objects.create(
            name="M365",
            slug="m365",
            kind=Connection.Kind.M365,
            config={"tenant_id": "t", "client_id": "c"},
        )
        self.m365.set_secret("s")
        self.m365.save()
        self.mailbox = Mailbox.objects.create(connection=self.m365, address="ca@example.org")

    def graph(self, stub):
        return m365.GraphClient(self.m365, http=httpx.Client(transport=httpx.MockTransport(stub)))

    def test_first_sync_is_a_baseline_and_returns_nothing(self):
        stub = GraphStub(
            {
                DELTA: (200, {"value": [{"id": "old"}], "@odata.nextLink": DELTA + "/p2"}),
                DELTA + "/p2": (
                    200,
                    {"value": [{"id": "old2"}], "@odata.deltaLink": DELTA + "/d1"},
                ),
            }
        )
        headers = m365.sync_mailbox(self.mailbox, on_behalf_of=self.user, client=self.graph(stub))
        self.assertEqual(headers, [])
        self.mailbox.refresh_from_db()
        self.assertEqual(self.mailbox.delta_link, DELTA + "/d1")
        self.assertIsNotNone(self.mailbox.baseline_at)
        self.assertIn("%24select=", str(stub.requests[1].url))

    def test_baseline_asks_only_for_mail_from_now_on(self):
        # Walking the whole inbox outlasts the cluster timeout; the baseline then never lands.
        stub = GraphStub({DELTA: (200, {"value": [], "@odata.deltaLink": DELTA + "/d1"})})
        m365.sync_mailbox(self.mailbox, on_behalf_of=self.user, client=self.graph(stub))
        query = stub.requests[1].url.params
        self.mailbox.refresh_from_db()
        self.assertEqual(
            query["$filter"],
            f"receivedDateTime ge {self.mailbox.baseline_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        )

    def test_next_sync_returns_new_mail_and_removals(self):
        self.mailbox.delta_link = DELTA + "/d1"
        self.mailbox.save()
        new = {
            "id": "m1",
            "subject": "Rechnung",
            "from": {"emailAddress": {"address": "a@b.de"}},
            "receivedDateTime": "2026-12-12T20:00:00Z",
            "hasAttachments": True,
        }
        stub = GraphStub(
            {
                DELTA + "/d1": (
                    200,
                    {
                        "value": [new, {"id": "m0", "@removed": {"reason": "deleted"}}],
                        "@odata.deltaLink": DELTA + "/d2",
                    },
                )
            }
        )
        headers = m365.sync_mailbox(self.mailbox, on_behalf_of=self.user, client=self.graph(stub))
        self.assertEqual([h.graph_id for h in headers], ["m1", "m0"])
        self.assertEqual(headers[0].sender, "a@b.de")
        self.assertTrue(headers[1].removed)
        entry = AuditEntry.objects.get(action="connections.mailbox_synced")
        self.assertNotIn("Rechnung", str(entry.details))
        self.assertEqual(entry.details["new"], 1)

    def test_expired_delta_link_raises(self):
        self.mailbox.delta_link = DELTA + "/d1"
        self.mailbox.save()
        stub = GraphStub({DELTA + "/d1": (410, {"error": {"code": "SyncStateNotFound"}})})
        with self.assertRaises(m365.DeltaExpired):
            m365.sync_mailbox(self.mailbox, on_behalf_of=self.user, client=self.graph(stub))

    def test_token_is_never_sent_outside_graph(self):
        client = self.graph(GraphStub({}))
        with self.assertRaises(m365.GraphError):
            client.get("https://evil.example.org/x")


class M365ReadOnlyContract(TestCase):
    """Microsoft 365 is read-only (ADR 0019) except for the allow-list of ADR 0035, ADR 0043 and
    ADR 0055: the Graph client has GET plus one ``write`` method that only sends the
    allow-listed calls. Moving goes to Deleted Items only; nothing is ever hard-deleted. A new
    mail or a forward is sent only to exactly one recipient, as the action of a proposal a person
    approved (ADR 0074), and so is a follow-up in the thread of a sent mail (ADR 0079);
    everything else is a draft."""

    def test_graph_client_has_no_write_methods(self):
        for name in ("post", "put", "patch", "delete", "send"):
            self.assertFalse(hasattr(m365.GraphClient, name), name)

    def _allowed(self, method, path, body):
        return any(
            method == m and pattern.match(path) and check(body)
            for m, pattern, check in m365.WRITE_ALLOW_LIST
        )

    def test_write_allow_list_is_categories_reply_trash_and_draft_only(self):
        # ADR 0056 adds two drafts: a forward (createForward) and a reply (createReply).
        # ADR 0074 adds sending a new mail (sendMail) and a forward (/forward) to one recipient.
        # ADR 0079 adds a reply to one named recipient (the follow-up on a sent mail).
        # ADR 0098 adds a reply and a forward with files a person attached before approval.
        self.assertEqual(
            [method for method, _p, _c in m365.WRITE_ALLOW_LIST],
            ["PATCH"] + ["POST"] * 11,
        )
        file = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "beleg.pdf",
            "contentType": "application/pdf",
            "contentBytes": "JVBERg==",
        }
        allowed = [
            ("PATCH", "/users/a/messages/1", {"categories": ["Jeeves"]}),
            ("POST", "/users/a/messages/1/reply", {"comment": "x"}),
            (
                "POST",
                "/users/a/messages/1/reply",
                {
                    "comment": "x",
                    "message": {"toRecipients": [{"emailAddress": {"address": "b@example.org"}}]},
                },
            ),
            ("POST", "/users/a/messages/1/move", {"destinationId": "deleteditems"}),
            ("POST", "/users/a/outlook/masterCategories", {"displayName": "Jeeves: Spam"}),
            (
                "POST",
                "/users/a/messages",
                {
                    "subject": "Nachfrage",
                    "body": {"contentType": "Text", "content": "Hallo"},
                    "toRecipients": [{"emailAddress": {"address": "b@example.org"}}],
                },
            ),
            (
                "POST",
                "/users/a/sendMail",
                {
                    "message": {
                        "subject": "Nachfrage",
                        "body": {"contentType": "Text", "content": "Hallo"},
                        "toRecipients": [{"emailAddress": {"address": "b@example.org"}}],
                    },
                    "saveToSentItems": True,
                },
            ),
            (
                "POST",
                "/users/a/sendMail",
                {
                    "message": {
                        "subject": "Nachfrage",
                        "body": {"contentType": "Text", "content": "Hallo"},
                        "toRecipients": [{"emailAddress": {"address": "b@example.org"}}],
                        "attachments": [file],
                    },
                    "saveToSentItems": True,
                },
            ),
            (
                "POST",
                "/users/a/messages/1/reply",
                {"comment": "x", "message": {"attachments": [file]}},
            ),
            (
                "POST",
                "/users/a/messages/1/forward",
                {
                    "comment": "x",
                    "toRecipients": [{"emailAddress": {"address": "b@example.org"}}],
                    "message": {"attachments": [file]},
                },
            ),
        ]
        for call in allowed:
            self.assertTrue(self._allowed(*call), call)
        refused = [
            ("DELETE", "/users/a/messages/1", {}),
            ("POST", "/users/a/messages/1/permanentDelete", {}),
            ("PATCH", "/users/a/messages/1", {"isRead": True}),
            ("POST", "/users/a/messages/1/move", {"destinationId": "inbox"}),
            ("POST", "/users/a/messages/1/move", {"destinationId": "recoverableitemsdeletions"}),
            ("POST", "/users/a/messages/1/copy", {"destinationId": "deleteditems"}),
            ("POST", "/users/a/outlook/masterCategories", {"displayName": "Rot"}),
            ("POST", "/users/a/outlook/masterCategories", {"displayName": "Jeevesx"}),
            ("POST", "/users/a/messages/1/reply", {"comment": "x", "toRecipients": []}),
            ("POST", "/users/a/messages/1/send", {}),
            ("POST", "/users/a/sendMail", {"message": {}}),
            # files only as file attachments, never with recipients of their own (ADR 0098)
            ("POST", "/users/a/messages/1/reply", {"comment": "x", "message": {"attachments": []}}),
            (
                "POST",
                "/users/a/messages/1/reply",
                {"comment": "x", "message": {"attachments": [{**file, "@odata.type": "x"}]}},
            ),
        ]
        for call in refused:
            self.assertFalse(self._allowed(*call), call)


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class OutlineClientTests(TestCase):
    def conn(self, url="https://out.example"):
        from jeeves.connections.models import Connection

        c = Connection(name="Outline", slug="outline", kind="outline", config={"url": url})
        c.set_secret("tok")
        return c

    def make(self, handler, url="https://out.example"):
        import httpx

        from jeeves.connections.outline import OutlineClient

        return OutlineClient(
            self.conn(url), http=httpx.Client(transport=httpx.MockTransport(handler))
        )

    def test_only_reading_endpoints_are_sent(self):
        from jeeves.connections.outline import OutlineError

        sent = []
        client = self.make(lambda r: sent.append(r) or httpx.Response(200, json={}))
        for endpoint in ("documents.update", "documents.delete", "documents.create"):
            with self.assertRaises(OutlineError) as ctx:
                client.post(endpoint, {})
            self.assertEqual(ctx.exception.reason, "not_read_only")
        self.assertEqual(sent, [])

    def test_https_is_required(self):
        from jeeves.connections.outline import OutlineError

        with self.assertRaises(OutlineError):
            self.make(lambda r: None, url="http://out.example")

    def test_documents_are_paged_with_bearer_token(self):
        import json

        import httpx

        from jeeves.connections import outline

        seen = []

        def handler(request):
            body = json.loads(request.content)
            seen.append((request.url.path, request.headers["Authorization"], body["offset"]))
            size = outline.PAGE_SIZE if body["offset"] == 0 else 1
            return httpx.Response(200, json={"data": [{"id": str(i)} for i in range(size)]})

        docs = list(self.make(handler).documents())
        self.assertEqual(len(docs), outline.PAGE_SIZE + 1)
        self.assertEqual(seen[0][:2], ("/api/documents.list", "Bearer tok"))
        self.assertEqual([s[2] for s in seen], [0, outline.PAGE_SIZE])

    def test_http_errors_become_outline_errors(self):
        import httpx

        from jeeves.connections.outline import OutlineError

        with self.assertRaises(OutlineError) as ctx:
            self.make(lambda r: httpx.Response(401)).post("auth.info")
        self.assertEqual((ctx.exception.status, ctx.exception.reason), (401, "http_error"))


class SuggestionTests(Base):
    def tool(self, name, annotations=None):
        return Tool(connection=self.conn, name=name, annotations=annotations or {})

    def test_annotations_win_over_the_name(self):
        self.assertEqual(suggest_classification(self.tool("x", {"readOnlyHint": True})), "read")
        self.assertEqual(
            suggest_classification(self.tool("beleg_suchen", {"readOnlyHint": False})), "write"
        )
        self.assertEqual(
            suggest_classification(
                self.tool("y", {"readOnlyHint": False, "destructiveHint": True})
            ),
            "blocked",
        )

    def test_reading_names_suggest_read_only_without_a_writing_word(self):
        for name in ["aufgaben_suchen", "beleg_abrufen", "list_items", "suche", "zeit_auswertung"]:
            self.assertEqual(suggest_classification(self.tool(name)), "read", name)
        for name in ["aufgabe_status_setzen", "beleg_anlegen", "mail_senden", "get_and_delete"]:
            self.assertEqual(suggest_classification(self.tool(name)), "", name)


class BulkClassifyTests(Base):
    def setUp(self):
        super().setUp()
        sync_tools(
            self.conn,
            [
                ToolSpec("a_suchen", "", SCHEMA, {"readOnlyHint": True}),
                ToolSpec("b_anlegen", "", SCHEMA),
                ToolSpec("c_loeschen", "", SCHEMA, {"destructiveHint": True}),
            ],
            on_behalf_of=self.user,
        )
        self.tools = {t.name: t for t in Tool.objects.all()}

    def seen(self, *names):
        return {self.tools[n].pk: self.tools[n].schema_hash for n in names}

    def test_suggestions_are_stored_and_never_classify(self):
        self.assertEqual(self.tools["a_suchen"].annotations, {"readOnlyHint": True})
        self.assertEqual(
            set(Tool.objects.values_list("classification", flat=True)), {"unclassified"}
        )

    def test_annotation_change_alone_keeps_the_classification(self):
        classify_tool(self.tools["a_suchen"], "read", by_user=self.user)
        sync_tools(
            self.conn,
            [ToolSpec("a_suchen", "", SCHEMA, {"readOnlyHint": False})],
            on_behalf_of=self.user,
        )
        tool = Tool.objects.get(name="a_suchen")
        self.assertEqual(tool.classification, "read")
        self.assertEqual(tool.annotations, {"readOnlyHint": False})

    def test_classifies_ticked_tools_with_one_audit_entry_each(self):
        report = classify_tools(self.seen("a_suchen", "b_anlegen"), "write", by_user=self.user)
        self.assertEqual(len(report.classified), 2)
        self.assertEqual(Tool.objects.get(name="b_anlegen").classification, "write")
        self.assertEqual(Tool.objects.get(name="c_loeschen").classification, "unclassified")
        self.assertEqual(AuditEntry.objects.filter(action="connections.tool_classified").count(), 2)

    def test_suggested_applies_each_tools_own_suggestion_and_skips_the_rest(self):
        report = classify_tools(
            self.seen("a_suchen", "b_anlegen", "c_loeschen"), SUGGESTED, by_user=self.user
        )
        self.assertEqual(report.skipped, ["agira/b_anlegen"])
        self.assertEqual(Tool.objects.get(name="a_suchen").classification, "read")
        self.assertEqual(Tool.objects.get(name="c_loeschen").classification, "blocked")
        self.assertEqual(Tool.objects.get(name="b_anlegen").classification, "unclassified")

    def test_changed_or_removed_tool_since_the_page_was_shown_is_skipped(self):
        seen = self.seen("a_suchen", "b_anlegen")
        sync_tools(
            self.conn,
            [ToolSpec("a_suchen", "neu", SCHEMA, {"readOnlyHint": True})],
            on_behalf_of=self.user,
        )
        report = classify_tools(seen, "read", by_user=self.user)
        self.assertEqual(report.classified, [])
        self.assertEqual(len(report.skipped), 2)
        self.assertFalse(Tool.objects.filter(classification="read").exists())

    def test_target_args_are_kept(self):
        tool = self.tools["b_anlegen"]
        classify_tool(tool, "blocked", by_user=self.user, target_args=["project"])
        classify_tools(self.seen("b_anlegen"), "write", by_user=self.user)
        tool.refresh_from_db()
        self.assertEqual((tool.classification, tool.target_args), ("write", ["project"]))

    def test_unknown_classification_is_refused(self):
        with self.assertRaises(ValueError):
            classify_tools(self.seen("a_suchen"), "unclassified_typo", by_user=self.user)

    def test_admin_action_uses_the_same_service(self):
        admin_user = get_user_model().objects.create_superuser("admin", password="pw")
        self.client.force_login(admin_user)
        response = self.client.post(
            "/admin/jeeves_connections/tool/",
            {
                "action": "classify_read",
                "_selected_action": [self.tools["a_suchen"].pk, self.tools["b_anlegen"].pk],
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Tool.objects.filter(classification="read").count(), 2)
        self.assertEqual(AuditEntry.objects.filter(action="connections.tool_classified").count(), 2)
