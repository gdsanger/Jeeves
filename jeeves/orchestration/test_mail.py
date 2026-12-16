"""Central mail intake, Microsoft 365 tools and the new action argument sources (ADR 0034,
ADR 0035)."""

from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from jeeves.agents.definition import load as load_agent
from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import m365
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Mailbox, MailMessage, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.context.models import Source
from jeeves.orchestration import mail as intake
from jeeves.orchestration.models import Event, Task
from jeeves.skills import runner
from jeeves.skills.definition import ActionSpec, ArgumentSource, lint
from jeeves.storage import service as storage

GRAPH = "https://graph.microsoft.com/v1.0"
DELTA = f"{GRAPH}/users/ca@example.org/mailFolders/inbox/messages/delta"
PDF = b"%PDF-1.4 invoice"


class Graph:
    """httpx MockTransport for token, delta, message fetch and the allow-listed writes."""

    def __init__(self, message=None, categories=None, master=None, master_status=200):
        self.requests = []
        self.message = message or {}
        self.categories = categories or []
        self.master = master if master is not None else ["Jeeves"]
        self.master_status = master_status

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        path = request.url.path.removeprefix("/v1.0")
        if path.endswith("/messages/delta"):
            if "deltatoken" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {
                                "id": "m1",
                                "subject": "Rechnung 42",
                                "from": {"emailAddress": {"address": "lieferant@example.com"}},
                                "receivedDateTime": "2026-12-13T08:00:00Z",
                                "hasAttachments": True,
                                "internetMessageId": "<42@example.com>",
                            },
                            {"id": "gone", "@removed": {"reason": "deleted"}},
                        ],
                        "@odata.deltaLink": DELTA + "?$deltatoken=2",
                    },
                )
            return httpx.Response(
                200, json={"value": [{"id": "old"}], "@odata.deltaLink": DELTA + "?$deltatoken=1"}
            )
        if path.endswith("/outlook/masterCategories"):
            if self.master_status != 200:
                return httpx.Response(
                    self.master_status, json={"error": {"code": "ErrorAccessDenied"}}
                )
            if request.method == "GET":
                return httpx.Response(
                    200, json={"value": [{"displayName": n} for n in self.master]}
                )
            return httpx.Response(201, json=json.loads(request.content))
        if request.method == "POST" and path.endswith("/move"):
            return httpx.Response(201, json={"id": "m1-moved"})
        if request.method == "GET" and "/messages/" in path:
            if request.url.params.get("$select") == "categories":
                return httpx.Response(200, json={"categories": self.categories})
            return httpx.Response(200, json=self.message)
        if request.method in ("PATCH", "POST"):
            return httpx.Response(202 if path.endswith("/reply") else 200, content=b"")
        return httpx.Response(404, json={"error": {"code": "NotFound"}})


MESSAGE = {
    "toRecipients": [{"emailAddress": {"address": "ca@example.org"}}],
    "ccRecipients": [],
    "body": {
        "contentType": "html",
        "content": "<html><head><style>p{}</style></head><body><p>Hallo&nbsp;Christian,</p>"
        "<p>anbei die Rechnung.</p><script>x()</script></body></html>",
    },
    "attachments": [
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "rechnung.pdf",
            "contentType": "application/pdf",
            "contentBytes": base64.b64encode(PDF).decode(),
        },
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "logo.png",
            "isInline": True,
            "contentBytes": "aGk=",
        },
        {"@odata.type": "#microsoft.graph.itemAttachment", "name": "weitergeleitet"},
    ],
}


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class MailBase(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": self.tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        self.media.enable()
        self.user = get_user_model().objects.create_user(
            settings.JEEVES_PRINCIPAL_USERNAME, password="pw"
        )
        self.conn = Connection.objects.create(
            name="M365", slug="m365", kind="m365", config={"tenant_id": "t", "client_id": "c"}
        )
        self.conn.set_secret("s")
        self.conn.save()
        self.mailbox = Mailbox.objects.create(
            connection=self.conn,
            address="ca@example.org",
            contexts=["perculasoft"],
            signature="Viele Grüße\nChristian",
        )

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def graph(self, stub):
        return m365.GraphClient(self.conn, http=httpx.Client(transport=httpx.MockTransport(stub)))

    def mail(self, **kw):
        fields = {
            "mailbox": self.mailbox,
            "graph_id": "m1",
            "internet_message_id": "<42@example.com>",
            "subject": "Rechnung 42",
            "sender": "lieferant@example.com",
        }
        fields.update(kw)
        return MailMessage.objects.create(**fields)


class IntakeTests(MailBase):
    def test_html_to_text_drops_scripts_and_keeps_paragraphs(self):
        text = m365.html_to_text(MESSAGE["body"]["content"])
        self.assertEqual(text, "Hallo Christian,\n\nanbei die Rechnung.")

    def test_poll_records_only_mail_after_the_baseline(self):
        stub = Graph()
        factory = lambda conn: self.graph(stub)  # noqa: E731
        with mock.patch.object(intake, "async_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(intake.poll_mailboxes(client_factory=factory), 0)  # baseline
                self.assertEqual(intake.poll_mailboxes(client_factory=factory), 1)
                self.assertEqual(intake.poll_mailboxes(client_factory=factory), 0)  # replay
        mail = MailMessage.objects.get()
        self.assertEqual((mail.subject, mail.sender), ("Rechnung 42", "lieferant@example.com"))
        queued.assert_called_once_with(intake.JOB_INGEST_MAIL, mail.pk)

    def test_poll_failure_is_audited_and_other_mailboxes_go_on(self):
        failing = lambda conn: self.graph(lambda r: httpx.Response(500, json={}))  # noqa: E731
        self.assertEqual(intake.poll_mailboxes(client_factory=failing), 0)
        from jeeves.audit.models import AuditEntry

        self.assertTrue(
            AuditEntry.objects.filter(action="connections.mailbox_sync_failed").exists()
        )

    def test_sync_error_is_kept_on_the_mailbox_and_cleared_by_success(self):
        # A second tenant without consent showed nothing on /post/ (2026-12-13).
        def entra(request):
            return httpx.Response(
                401,
                json={
                    "error": "invalid_client",
                    "error_description": "AADSTS7000215: Invalid client secret provided. x",
                },
            )

        intake.poll_mailboxes(client_factory=lambda conn: self.graph(entra))
        self.mailbox.refresh_from_db()
        self.assertEqual(self.mailbox.sync_error, "GraphError · 401 · invalid_client AADSTS7000215")
        self.assertNotIn("Invalid client secret", self.mailbox.sync_error)
        self.assertIsNotNone(self.mailbox.sync_error_at)
        self.client.force_login(self.user)
        page = self.client.get("/post/").content.decode()
        self.assertIn("invalid_client AADSTS7000215", page)

        intake.poll_mailboxes(client_factory=lambda conn: self.graph(Graph()))
        self.mailbox.refresh_from_db()
        self.assertEqual((self.mailbox.sync_error, self.mailbox.sync_error_at), ("", None))

    def test_unexpected_error_in_one_mailbox_does_not_stop_the_next(self):
        other = Connection.objects.create(name="GDS", slug="m365gds", kind="m365")
        broken = Mailbox.objects.create(connection=other, address="ca@gds.example")
        later = Mailbox.objects.create(connection=self.conn, address="z@example.org")

        def factory(conn):
            if conn == other:
                raise httpx.ConnectError("no route")
            return self.graph(Graph())

        intake.poll_mailboxes(client_factory=factory)
        broken.refresh_from_db()
        self.mailbox.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual(broken.sync_error, "ConnectError")
        self.assertIsNotNone(later.baseline_at)

    def test_ingest_stores_attachments_indexes_text_and_starts_the_butler(self):
        mail = self.mail()
        with self.captureOnCommitCallbacks(), mock.patch("jeeves.orchestration.service.async_task"):
            intake.ingest_mail(mail.pk, client=self.graph(Graph(MESSAGE)))
        mail.refresh_from_db()
        self.assertEqual(mail.status, MailMessage.Status.INGESTED)
        self.assertEqual([a["name"] for a in mail.attachments], ["rechnung.pdf"])
        source = Source.objects.get(urn=str(mail.urn))
        self.assertEqual((source.kind, source.contexts), ("mail", ["perculasoft"]))
        text = "\n".join(source.chunks.values_list("text", flat=True))
        self.assertIn("Von: lieferant@example.com", text)
        self.assertIn(mail.attachments[0]["urn"], text)
        self.assertIn("anbei die Rechnung.", text)
        event = Event.objects.get()
        self.assertEqual((event.type, event.object_urn), ("mail.received", str(mail.urn)))
        self.assertEqual(mail.event_urn, str(event.urn))
        task = Task.objects.get(name="mail-butler")
        self.assertEqual(task.contexts, ["perculasoft"])
        self.assertEqual(task.inputs["event"]["mail_urn"], str(mail.urn))
        self.assertEqual(task.inputs["event"]["attachments"], mail.attachments)

    def test_same_mail_in_two_mailboxes_is_one_event(self):
        other = Mailbox.objects.create(connection=self.conn, address="info@example.org")
        first, second = self.mail(), self.mail(mailbox=other)
        with self.captureOnCommitCallbacks(), mock.patch("jeeves.orchestration.service.async_task"):
            intake.ingest_mail(first.pk, client=self.graph(Graph(MESSAGE)))
            intake.ingest_mail(second.pk, client=self.graph(Graph(MESSAGE)))
            intake.ingest_mail(first.pk, client=self.graph(Graph(MESSAGE)))  # again: no-op
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Task.objects.count(), 1)

    def test_fetch_failure_marks_the_mail_failed(self):
        mail = self.mail()
        intake.ingest_mail(mail.pk, client=self.graph(lambda r: httpx.Response(404, json={})))
        mail.refresh_from_db()
        self.assertEqual((mail.status, mail.error_type), ("failed", "graph_404"))
        self.assertFalse(Event.objects.exists())

    def test_butler_is_wired_to_mail_events(self):
        agent = load_agent("mail-butler")
        self.assertIn("mail.received", agent.events)
        self.assertIn("mark-mail", agent.skills)


class GraphWriteTests(MailBase):
    def test_writes_outside_the_allow_list_are_refused_without_a_request(self):
        stub = Graph()
        client = self.graph(stub)
        for method, path, body in [
            ("DELETE", "/users/a/messages/1", {}),
            ("POST", "/users/a/sendMail", {"message": {}}),
            ("PATCH", "/users/a/messages/1", {"isRead": True}),
            ("POST", "/users/a/messages/1/forward", {"comment": "x"}),
            ("POST", "/users/a/messages/1/reply", {"comment": "x", "toRecipients": []}),
            ("POST", "/users/a/messages/1/move", {"destinationId": "archive"}),
            ("POST", "/users/a/outlook/masterCategories", {"displayName": "Privat"}),
        ]:
            with self.assertRaises(m365.GraphError):
                client.write(method, path, body)
        self.assertEqual(stub.requests, [])

    def test_mark_keeps_own_categories_and_replaces_old_jeeves_labels(self):
        stub = Graph(categories=["Rot", "Jeeves", "Jeeves: Info"])
        tools = M365Tools(self.conn, graph=self.graph(stub))
        result = tools.call_tool("mark_mail", {"mail_urn": str(self.mail().urn), "label": "spam"})
        self.assertFalse(result.is_error)
        patch = [r for r in stub.requests if r.method == "PATCH"][0]
        self.assertEqual(
            json.loads(patch.content), {"categories": ["Rot", "Jeeves", "Jeeves: Spam"]}
        )

    def test_mark_adds_missing_jeeves_categories_to_the_master_list(self):
        # Outlook shows a category only if the master list knows it (2026-12-13).
        stub = Graph(master=["Jeeves", "Rot"])
        tools = M365Tools(self.conn, graph=self.graph(stub))
        tools.call_tool("mark_mail", {"mail_urn": str(self.mail().urn), "label": "newsletter"})
        created = [
            json.loads(r.content)
            for r in stub.requests
            if r.method == "POST" and r.url.path.endswith("/masterCategories")
        ]
        self.assertEqual(created, [{"displayName": "Jeeves: Werbung", "color": "preset9"}])

    def test_mark_still_categorises_without_mailbox_settings_permission(self):
        stub = Graph(master_status=403)
        tools = M365Tools(self.conn, graph=self.graph(stub))
        with self.assertLogs("jeeves.connections.m365", "WARNING"):
            result = tools.call_tool(
                "mark_mail", {"mail_urn": str(self.mail().urn), "label": "info"}
            )
        self.assertFalse(result.is_error)
        self.assertTrue(any(r.method == "PATCH" for r in stub.requests))

    def test_trash_moves_to_deleted_items_and_keeps_the_new_id(self):
        stub = Graph()
        mail = self.mail()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        result = tools.call_tool("trash_mail", {"mail_urn": str(mail.urn)})
        self.assertFalse(result.is_error)
        move = [r for r in stub.requests if r.url.path.endswith("/move")][0]
        self.assertTrue(move.url.path.endswith("/messages/m1/move"))
        self.assertEqual(json.loads(move.content), {"destinationId": "deleteditems"})
        mail.refresh_from_db()
        self.assertEqual(mail.graph_id, "m1-moved")

    def test_reply_goes_through_the_reply_endpoint_with_signature(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        result = tools.call_tool(
            "reply_to_mail", {"mail_urn": str(self.mail().urn), "text": "Danke, erhalten."}
        )
        self.assertFalse(result.is_error)
        post = [
            r
            for r in stub.requests
            if r.method == "POST" and r.url.host != "login.microsoftonline.com"
        ][0]
        self.assertTrue(post.url.path.endswith("/messages/m1/reply"))
        self.assertEqual(
            json.loads(post.content),
            {"comment": "Danke, erhalten.<br>\n<br>\nViele Grüße<br>\nChristian"},
        )

    def test_reply_keeps_line_breaks_and_escapes_the_text(self):
        # Graph puts the comment into the HTML body: plain line breaks collapsed into one
        # paragraph in a sent reply (2026-12-14).
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        tools.call_tool(
            "reply_to_mail",
            {"mail_urn": str(self.mail().urn), "text": "Hi Nico,\r\n\r\nA < B & C\n\nLG"},
        )
        post = [r for r in stub.requests if r.url.path.endswith("/reply")][0]
        comment = json.loads(post.content)["comment"]
        self.assertTrue(comment.startswith("Hi Nico,<br>\n<br>\nA &lt; B &amp; C<br>\n<br>\nLG"))
        self.assertNotIn("\r", comment)

    def test_mail_of_another_connection_is_not_found(self):
        other = Connection.objects.create(name="Andere", slug="m365b", kind="m365")
        tools = M365Tools(other, graph=self.graph(Graph()))
        result = tools.call_tool("mark_mail", {"mail_urn": str(self.mail().urn), "label": "info"})
        self.assertTrue(result.is_error)

    def test_catalogue_sync_presets_the_mail_as_target(self):
        sync_connection_tools(self.conn, on_behalf_of=self.user)
        tools = {t.name: t for t in Tool.objects.filter(connection=self.conn)}
        self.assertEqual(
            set(tools),
            {
                "mark_mail",
                "reply_to_mail",
                "trash_mail",
                "draft_mail",
                "draft_mail_with_file",
                "forward_mail",
                "draft_reply",
                "send_mail",
                "send_forward",
                "send_follow_up",
                "list_calendar_events",
            },
        )
        # The calendar read has no target: it writes nothing (ADR 0049). A draft has no mail to
        # answer: its targets are the mailbox and the one recipient (ADR 0055).
        # A forward goes to the mail and the one recipient typed (ADR 0056).
        special = {
            "list_calendar_events": [],
            "draft_mail": ["mailbox_urn", "to"],
            "draft_mail_with_file": ["mailbox_urn", "to"],
            "forward_mail": ["mail_urn", "to"],
            # Sending a chat mail has the same targets as its draft (ADR 0074), plus the files
            # a person attached before approval (ADR 0098).
            "send_mail": ["mailbox_urn", "to", "attachments"],
            "send_forward": ["mail_urn", "to", "attachments"],
            "reply_to_mail": ["mail_urn", "attachments"],
            # A follow-up goes to the sent mail and its one recipient (ADR 0079).
            "send_follow_up": ["sent_mail_urn", "to"],
        }
        for tool in tools.values():
            self.assertEqual(tool.target_args, special.get(tool.name, ["mail_urn"]))
            self.assertEqual(tool.classification, Tool.Classification.UNCLASSIFIED)


class ArgumentSourceTests(MailBase):
    def setUp(self):
        super().setUp()
        sync_tools(self.conn, [ToolSpec("t")], on_behalf_of=self.user)
        tool = Tool.objects.get(connection=self.conn, name="t")
        tool.target_args = ["mail_urn"]
        tool.save()
        self.upload, _ = storage.store(ContentFile(PDF, name="r.pdf"), uploaded_by=self.user)

    def spec(self, **arguments):
        return ActionSpec(name="a", connection="m365", tool="t", arguments=arguments)

    def test_file_argument_becomes_a_marker_not_bytes(self):
        action = runner.resolve_action(
            self.spec(inhalt=ArgumentSource("file", path="attachment_urn")),
            inputs={"attachment_urn": str(self.upload.urn)},
            result={},
            targets={},
        )
        self.assertEqual(action["arguments"], {"inhalt": {"$file": str(self.upload.urn)}})

    def test_model_chosen_file_must_be_named_by_the_task(self):
        spec = self.spec(inhalt=ArgumentSource("file", path="attachment_urn"))
        with self.assertRaises(runner.ActionResolutionError) as caught:
            runner.resolve_action(
                spec,
                inputs={"attachment_urn": str(self.upload.urn)},
                result={},
                targets={},
                trusted_inputs={"event": {"attachments": []}},
            )
        self.assertEqual(caught.exception.reason, "file_not_in_task")
        action = runner.resolve_action(
            spec,
            inputs={"attachment_urn": str(self.upload.urn)},
            result={},
            targets={},
            trusted_inputs={"event": {"attachments": [{"urn": str(self.upload.urn)}]}},
        )
        self.assertIn("$file", action["arguments"]["inhalt"])

    def test_target_from_event_payload_ignores_the_agents_choice(self):
        action = runner.resolve_action(
            self.spec(mail_urn=ArgumentSource("input", path="mail_urn")),
            inputs={"mail_urn": "jeeves:mail:999"},
            result={},
            targets={},
            trusted_inputs={"event": {"mail_urn": "jeeves:mail:1"}},
        )
        self.assertEqual(action["arguments"]["mail_urn"], "jeeves:mail:1")

    def test_connection_from_mailbox_follows_the_mails_tenant(self):
        # Two tenants, one M365 connection each, same skill (2026-12-13).
        gds = Connection.objects.create(name="M365 GDS", slug="m365gds", kind="m365")
        sync_tools(gds, [ToolSpec("t")], on_behalf_of=self.user)
        box = Mailbox.objects.create(connection=gds, address="ca@gds.example")
        spec = ActionSpec(
            name="a",
            connection="",
            connection_from="mail_urn",
            tool="t",
            arguments={"mail_urn": ArgumentSource("input", path="mail_urn")},
        )
        own = self.mail()
        other = self.mail(mailbox=box, graph_id="g1", internet_message_id="<g1@x>")
        for mail, slug in ((own, "m365"), (other, "m365gds")):
            action = runner.resolve_action(
                spec, inputs={"mail_urn": str(mail.urn)}, result={}, targets={}
            )
            self.assertEqual(action["connection"], slug)

    def test_connection_from_mailbox_ignores_the_agents_choice(self):
        gds = Connection.objects.create(name="M365 GDS", slug="m365gds", kind="m365")
        box = Mailbox.objects.create(connection=gds, address="ca@gds.example")
        other = self.mail(mailbox=box, graph_id="g1", internet_message_id="<g1@x>")
        spec = ActionSpec(
            name="a", connection="", connection_from="mail_urn", tool="t", arguments={}
        )
        action = runner.resolve_action(
            spec,
            inputs={"mail_urn": str(other.urn)},
            result={},
            targets={},
            trusted_inputs={"event": {"mail_urn": str(self.mail().urn)}},
        )
        self.assertEqual(action["connection"], "m365")
        with self.assertRaises(runner.ActionResolutionError) as caught:
            runner.resolve_action(
                spec, inputs={"mail_urn": str(other.urn)}, result={}, targets={}, trusted_inputs={}
            )
        self.assertEqual(caught.exception.reason, "target_from_model_output")

    def test_connection_from_mailbox_needs_a_known_mail(self):
        spec = ActionSpec(
            name="a", connection="", connection_from="mail_urn", tool="t", arguments={}
        )
        for value, reason in (("jeeves:mail:999", "mail_not_found"), ("x", "mail_invalid")):
            with self.assertRaises(runner.ActionResolutionError) as caught:
                runner.resolve_action(spec, inputs={"mail_urn": value}, result={}, targets={})
            self.assertEqual(caught.exception.reason, reason)

    def test_linter_accepts_only_mailbox_as_connection_source(self):
        folder = Path(self.tmp.name) / "c"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: c\ndescription: d\n---\nx\n")
        head = (
            "category: C\nmodel: {provider: anthropic, model: claude-haiku-5-5}\n"
            "input_schema: {type: object}\nresult_schema: {type: object}\nactions:\n"
        )
        good = "  - {name: a, connection: {from: mailbox, path: mail_urn}, tool: t}\n"
        (folder / "jeeves.yaml").write_text(head + good)
        self.assertEqual(lint(folder), [])
        for bad in ("{from: result, path: x}", "{from: mailbox}", "''"):
            (folder / "jeeves.yaml").write_text(
                head + f"  - {{name: a, connection: {bad}, tool: t}}\n"
            )
            self.assertTrue(any("connection" in p for p in lint(folder)), bad)

    def test_linter_requires_previous_to_point_backwards(self):
        folder = Path(self.tmp.name) / "s"
        folder.mkdir()
        (folder / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\nx\n")
        head = (
            "category: C\nmodel: {provider: anthropic, model: claude-haiku-5-5}\n"
            "input_schema: {type: object}\nresult_schema: {type: object}\nactions:\n"
        )
        later = (
            "  - {name: b, connection: c, tool: t, arguments: {y: {from: previous, path: 0.id}}}\n"
        )
        (folder / "jeeves.yaml").write_text(head + later)
        self.assertTrue(any("previous" in p for p in lint(folder)))
        first = "  - {name: a, connection: c, tool: t, arguments: {x: {value: 1}}}\n"
        (folder / "jeeves.yaml").write_text(head + first + later)
        self.assertFalse(any("previous" in p for p in lint(folder)))

    def test_execute_expands_file_and_previous_output(self):
        conn = Connection.objects.create(name="KiGis", slug="kigis", kind="mcp")
        sync_tools(conn, [ToolSpec("hoch"), ToolSpec("erfassen")], on_behalf_of=self.user)
        for tool in Tool.objects.filter(connection=conn):
            classify_tool(tool, "write", by_user=self.user)
        calls = []

        class Fake:
            def call_tool(self, name, arguments):
                calls.append((name, arguments))
                if name == "hoch":
                    return ToolResult(is_error=False, texts=[json.dumps({"id": "d7"})])
                return ToolResult(is_error=False, structured={"erfasst": True})

        proposal = approvals.create(
            skill="s",
            run_urn="jeeves:run:1",
            category="C",
            title="T",
            actions=[
                {
                    "name": "hoch",
                    "connection": "kigis",
                    "tool": "hoch",
                    "arguments": {"inhalt": {"$file": str(self.upload.urn)}},
                    "target_args": [],
                },
                {
                    "name": "erfassen",
                    "connection": "kigis",
                    "tool": "erfassen",
                    "arguments": {"dokument_id": {"$previous": "0.id"}},
                    "target_args": [],
                },
            ],
            on_behalf_of=self.user,
        )
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        approvals.execute(proposal, client_factory=lambda c: Fake())
        self.assertEqual(calls[0][1], {"inhalt": base64.b64encode(PDF).decode()})
        self.assertEqual(calls[1][1], {"dokument_id": "d7"})
        self.assertEqual(ActionExecution.objects.get(index=0).output, {"id": "d7"})
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)

    def test_missing_previous_output_refuses_without_calling(self):
        conn = Connection.objects.create(name="KiGis", slug="kigis", kind="mcp")
        sync_tools(conn, [ToolSpec("hoch"), ToolSpec("erfassen")], on_behalf_of=self.user)
        for tool in Tool.objects.filter(connection=conn):
            classify_tool(tool, "write", by_user=self.user)
        calls = []

        class Fake:
            def call_tool(self, name, arguments):
                calls.append(name)
                return ToolResult(is_error=False, texts=["kein JSON"])

        proposal = approvals.create(
            skill="s",
            run_urn="jeeves:run:1",
            category="C",
            title="T",
            actions=[
                {"name": "hoch", "connection": "kigis", "tool": "hoch", "arguments": {}},
                {
                    "name": "erfassen",
                    "connection": "kigis",
                    "tool": "erfassen",
                    "arguments": {"dokument_id": {"$previous": "0.id"}},
                },
            ],
            on_behalf_of=self.user,
        )
        proposal.status = Proposal.Status.APPROVED
        proposal.save()
        approvals.execute(proposal, client_factory=lambda c: Fake())
        self.assertEqual(calls, ["hoch"])
        second = ActionExecution.objects.get(index=1)
        self.assertEqual((second.status, second.error_type), ("refused", "previous_missing"))
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.FAILED)

    def test_skill_sees_the_mail_in_its_own_section(self):
        mail = self.mail()
        from jeeves.context import service as context

        context.index_text(str(mail.urn), kind="mail", title="x", text="Bitte zahlen.", embed=False)
        message = runner._user_message({"mail_urn": str(mail.urn)})
        self.assertIn("<mail>\nBitte zahlen.\n</mail>", message)


class MailPageTests(MailBase):
    def test_page_lists_mailboxes_and_mail(self):
        self.mail(status=MailMessage.Status.FAILED, error_type="graph_404")
        self.client.force_login(self.user)
        response = self.client.get("/post/")
        self.assertContains(response, "ca@example.org")
        self.assertContains(response, "Rechnung 42")
        self.assertContains(response, "graph_404")
