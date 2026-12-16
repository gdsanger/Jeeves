"""Mail bodies edited as HTML before approval, and refused proposals proposed again (ADR 0073)."""

import json
from pathlib import Path

import yaml
from django.test import SimpleTestCase
from django.urls import reverse

from jeeves.approvals import service
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import mail_html
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import MAIL_BODY_ARGS, TOOLS, M365Tools
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import sync_connection_tools

from .test_mail import Graph, MailBase


class SanitizeTests(SimpleTestCase):
    def test_keeps_formatting_and_drops_everything_else(self):
        dirty = (
            '<p style="color:red" onclick="x()">Hallo <strong>Herr</strong> <em>S</em></p>'
            "<script>alert(1)</script><img src=x onerror=y><ul><li>eins</li></ul>"
            '<a href="javascript:alert(1)">böse</a> '
            '<a href="https://example.org" target="_x">gut</a>'
            "<style>p{}</style><!-- note --><iframe src=x></iframe>"
        )
        clean = mail_html.sanitize(dirty)
        self.assertIn("<p>Hallo <strong>Herr</strong> <em>S</em></p>", clean)
        self.assertIn("<ul><li>eins</li></ul>", clean)
        self.assertIn('href="https://example.org"', clean)
        for bad in ("script", "onclick", "style", "img", "onerror", "javascript", "iframe", "<!--"):
            self.assertNotIn(bad, clean)
        self.assertNotIn("target", clean)

    def test_plain_text_becomes_escaped_html_with_line_breaks(self):
        self.assertEqual(mail_html.from_text("A < B\r\n\r\nC"), "A &lt; B<br>\n<br>\nC")

    def test_plain_version_of_html(self):
        text = mail_html.to_text("<p>Hallo,</p><p>Zeile 1<br>Zeile 2</p><ul><li>eins</li></ul>")
        self.assertEqual(text, "Hallo,\n\nZeile 1\nZeile 2\n\n- eins")


class ModelNeverWritesHtmlContract(SimpleTestCase):
    """The ``html`` argument comes only from a person's edit in the app, never from a skill."""

    def test_no_skill_maps_an_html_argument(self):
        root = Path(__file__).resolve().parents[2]
        for path in list((root / "skills").glob("*/jeeves.yaml")) + list(
            (root / "agents").glob("*/agent.yaml")
        ):
            meta = yaml.safe_load(path.read_text()) or {}
            for action in meta.get("actions") or []:
                self.assertNotIn("html", action.get("arguments") or {}, path)

    def test_every_mail_tool_takes_html(self):
        schemas = {t.name: t.input_schema for t in TOOLS}
        for name in MAIL_BODY_ARGS:
            self.assertIn("html", schemas[name]["properties"], name)
            self.assertNotIn("html", schemas[name]["required"], name)


class SendEditedHtmlTests(MailBase):
    def posted(self, stub, suffix):
        return json.loads([r for r in stub.requests if r.url.path.endswith(suffix)][0].content)

    def test_reply_sends_the_sanitized_html_with_signature(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        result = tools.call_tool(
            "reply_to_mail",
            {
                "mail_urn": str(self.mail().urn),
                "text": "Hallo",
                "html": "<p>Hallo <b>Herr</b></p><script>x</script>",
            },
        )
        self.assertFalse(result.is_error)
        self.assertEqual(
            self.posted(stub, "/reply")["comment"],
            "<p>Hallo <b>Herr</b></p><br>\n<br>\nViele Grüße<br>\nChristian",
        )

    def test_reply_draft_and_forward_use_the_html(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        urn = str(self.mail().urn)
        tools.call_tool("draft_reply", {"mail_urn": urn, "text": "x", "html": "<p>Antwort</p>"})
        tools.call_tool(
            "forward_mail",
            {"mail_urn": urn, "to": "a@example.com", "comment": "x", "html": "<p>Zur Info</p>"},
        )
        self.assertTrue(self.posted(stub, "/createReply")["comment"].startswith("<p>Antwort</p>"))
        self.assertTrue(
            self.posted(stub, "/createForward")["comment"].startswith("<p>Zur Info</p>")
        )

    def test_new_draft_becomes_html_only_when_edited(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        base = {
            "mailbox_urn": str(self.mailbox.urn),
            "to": "a@example.com",
            "subject": "Betreff",
            "text": "Hallo",
        }
        tools.call_tool("draft_mail", base)
        tools.call_tool("draft_mail", {**base, "html": "<p>Hallo <u>du</u></p>"})
        bodies = [
            json.loads(r.content)["body"]
            for r in stub.requests
            if r.method == "POST" and r.url.path.endswith("/messages")
        ]
        self.assertEqual(
            bodies[0], {"contentType": "Text", "content": "Hallo\n\nViele Grüße\nChristian"}
        )
        self.assertEqual(bodies[1]["contentType"], "HTML")
        self.assertTrue(bodies[1]["content"].startswith("<p>Hallo <u>du</u></p><br>"))

    def test_without_html_the_plain_text_is_sent_as_before(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        tools.call_tool("reply_to_mail", {"mail_urn": str(self.mail().urn), "text": "A\nB"})
        self.assertTrue(self.posted(stub, "/reply")["comment"].startswith("A<br>\nB<br>"))


class EditBeforeApprovalTests(MailBase):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user)
        classify_tool(
            Tool.objects.get(connection=self.conn, name="reply_to_mail"), "write", by_user=self.user
        )
        self.stub = Graph()
        self.client_factory = lambda connection: M365Tools(connection, graph=self.graph(self.stub))
        self._orig = service.call_tool

        def fake_call(connection, tool, arguments, *, on_behalf_of, client=None):
            return self._orig(
                connection,
                tool,
                arguments,
                on_behalf_of=on_behalf_of,
                client=self.client_factory(connection),
            )

        service.call_tool = fake_call

    def tearDown(self):
        service.call_tool = self._orig
        super().tearDown()

    def reply_proposal(self):
        self.mail_urn = str(self.mail().urn)
        return service.create(
            skill="draft-mail-reply",
            run_urn="jeeves:run:166",
            category="C",
            title="Antwort",
            actions=[
                {
                    "name": "send_reply",
                    "connection": "m365",
                    "tool": "reply_to_mail",
                    "arguments": {"mail_urn": self.mail_urn, "text": "Hallo [Termin]"},
                    "target_args": ["mail_urn"],
                }
            ],
            on_behalf_of=self.user,
        )

    def test_edited_html_is_stored_sanitized_and_sent_exactly(self):
        proposal = self.reply_proposal()
        old = proposal.fingerprint
        proposal = service.correct_mail_body(
            proposal,
            by_user=self.user,
            action_index=0,
            html='<p>Hallo, bis <strong>Freitag</strong>.</p><p onclick="x">Gruß</p>',
            expected_fingerprint=old,
        )
        arguments = proposal.actions[0]["arguments"]
        self.assertEqual(
            arguments["html"], "<p>Hallo, bis <strong>Freitag</strong>.</p><p>Gruß</p>"
        )
        self.assertEqual(arguments["text"], "Hallo, bis Freitag.\n\nGruß")
        self.assertEqual(arguments["mail_urn"], self.mail_urn)  # the target stays
        self.assertNotEqual(proposal.fingerprint, old)
        with self.assertRaises(service.ProposalError):
            service.approve(proposal, by_user=self.user, expected_fingerprint=old)
        proposal = service.approve(
            proposal, by_user=self.user, expected_fingerprint=proposal.fingerprint
        )
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        comment = json.loads(
            [r for r in self.stub.requests if r.url.path.endswith("/reply")][0].content
        )["comment"]
        self.assertTrue(
            comment.startswith("<p>Hallo, bis <strong>Freitag</strong>.</p><p>Gruß</p>")
        )

    def test_edit_of_an_outdated_version_is_refused(self):
        proposal = self.reply_proposal()
        with self.assertRaises(service.ProposalError) as ctx:
            service.correct_mail_body(
                proposal,
                by_user=self.user,
                action_index=0,
                html="<p>x</p>",
                expected_fingerprint="alt",
            )
        self.assertEqual(ctx.exception.reason, "stale")

    def test_empty_body_and_other_actions_are_refused(self):
        proposal = self.reply_proposal()
        with self.assertRaises(service.ProposalError) as ctx:
            service.correct_mail_body(
                proposal,
                by_user=self.user,
                action_index=0,
                html="<script>x</script>",
                expected_fingerprint=proposal.fingerprint,
            )
        self.assertEqual(ctx.exception.reason, "mail_empty")
        Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        other = service.create(
            skill="x",
            run_urn="jeeves:run:1",
            category="C",
            title="T",
            actions=[
                {
                    "name": "a",
                    "connection": "agira",
                    "tool": "reply_to_mail",
                    "arguments": {"text": "x"},
                    "target_args": [],
                }
            ],
            on_behalf_of=self.user,
        )
        with self.assertRaises(service.ProposalError) as ctx:
            service.correct_mail_body(
                other,
                by_user=self.user,
                action_index=0,
                html="<p>x</p>",
                expected_fingerprint=other.fingerprint,
            )
        self.assertEqual(ctx.exception.reason, "not_mail")

    def test_plain_correction_drops_an_older_html_edit(self):
        proposal = self.reply_proposal()
        proposal = service.correct_mail_body(
            proposal,
            by_user=self.user,
            action_index=0,
            html="<p>alt</p>",
            expected_fingerprint=proposal.fingerprint,
        )
        proposal = service.correct(
            proposal, by_user=self.user, action_index=0, arguments={"text": "neu"}
        )
        self.assertNotIn("html", proposal.actions[0]["arguments"])

    def test_refused_by_daily_limit_can_be_proposed_again_once(self):
        self.conn.daily_write_limit = 0
        self.conn.save()
        proposal = self.reply_proposal()
        proposal = service.approve(
            proposal, by_user=self.user, expected_fingerprint=proposal.fingerprint
        )
        self.assertEqual(proposal.status, Proposal.Status.FAILED)
        self.assertEqual(proposal.executions.get().error_type, "daily_write_limit")
        self.assertTrue(service.can_repropose(proposal))
        fresh = service.repropose(proposal, by_user=self.user)
        self.assertEqual(fresh.status, Proposal.Status.PENDING)
        self.assertEqual(fresh.retry_of, proposal)
        self.assertEqual(fresh.actions, proposal.actions)
        with self.assertRaises(service.ProposalError):
            service.repropose(proposal, by_user=self.user)
        self.conn.daily_write_limit = 20
        self.conn.save()
        fresh = service.approve(fresh, by_user=self.user, expected_fingerprint=fresh.fingerprint)
        self.assertEqual(fresh.status, Proposal.Status.EXECUTED)
        self.assertEqual(len([r for r in self.stub.requests if r.url.path.endswith("/reply")]), 1)

    def test_an_action_that_may_have_written_is_never_proposed_again(self):
        proposal = self.reply_proposal()
        proposal.status = Proposal.Status.FAILED
        proposal.save()
        ActionExecution.objects.create(
            proposal=proposal, index=0, name="send_reply", status="error", error_type="tool_error"
        )
        self.assertFalse(service.can_repropose(proposal))
        with self.assertRaises(service.ProposalError):
            service.repropose(proposal, by_user=self.user)

    def test_page_shows_the_editor_and_saves_and_approves(self):
        self.client.force_login(self.user)
        proposal = self.reply_proposal()
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "data-mail-editor")
        self.assertContains(page, "Hallo [Termin]")
        self.assertContains(page, "Speichern und freigeben")
        self.assertNotContains(page, reverse("web:proposal_approve", args=[proposal.pk]))
        response = self.client.post(
            reverse("web:proposal_mail_body", args=[proposal.pk]),
            {
                "action_index": "0",
                "fingerprint": proposal.fingerprint,
                "html": "<p>Hallo, bis <em>heute Abend</em></p><script>x</script>",
                "approve": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(
            proposal.actions[0]["arguments"]["html"], "<p>Hallo, bis <em>heute Abend</em></p>"
        )
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "<p>Hallo, bis <em>heute Abend</em></p>", html=False)
        self.assertNotContains(page, "<script>x</script>")

    def test_page_offers_to_propose_a_refused_proposal_again(self):
        self.client.force_login(self.user)
        self.conn.daily_write_limit = 0
        self.conn.save()
        proposal = self.reply_proposal()
        service.approve(proposal, by_user=self.user, expected_fingerprint=proposal.fingerprint)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Erneut zur Freigabe vorschlagen")
        self.assertContains(page, "Tageslimit")
        response = self.client.post(reverse("web:proposal_repropose", args=[proposal.pk]))
        fresh = Proposal.objects.get(retry_of=proposal)
        self.assertRedirects(response, reverse("web:proposal", args=[fresh.pk]))
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertNotContains(page, "Erneut zur Freigabe vorschlagen")


ISARTEC_LIKE_SIGNATURE = (
    '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
    'style="border-collapse:collapse; font-family:Arial; color:#3A3A3C;">'
    '<tr><td height="2" style="height:2px; background-color:#02566E;">&nbsp;</td></tr>'
    '<tr><td style="font-size:12px; position:fixed;"><span style="font-weight:bold; '
    'color:#02566E;">ISAR</span>TEC <a href="mailto:ca@example.com" style="color:#02566E;" '
    'onclick="x()">ca@example.com</a></td></tr></table>'
)


class SignatureTests(SimpleTestCase):
    def test_plain_text_signature_is_escaped_as_before(self):
        self.assertEqual(
            mail_html.signature("Viele Grüße\nChristian <ca@example.com>"),
            "Viele Grüße<br>\nChristian &lt;ca@example.com&gt;",
        )
        self.assertFalse(mail_html.is_html("Christian <ca@example.com>"))
        self.assertFalse(mail_html.is_html("<a@example.com>"))
        self.assertEqual(mail_html.signature("  "), "")

    def test_html_signature_keeps_layout_and_styles(self):
        self.assertTrue(mail_html.is_html(ISARTEC_LIKE_SIGNATURE))
        html = mail_html.signature(ISARTEC_LIKE_SIGNATURE)
        self.assertIn('<table role="presentation" cellpadding="0"', html)
        self.assertIn("background-color:#02566E", html)
        self.assertIn('<span style="font-weight:bold;color:#02566E">ISAR</span>', html)
        self.assertIn('href="mailto:ca@example.com"', html)
        self.assertNotIn("&lt;table", html)

    def test_html_signature_drops_what_the_allow_list_does_not_name(self):
        dirty = (
            '<div class="x" id="y" style="position:absolute; color:red">Gruß'
            '<img src="https://example.org/logo.png"><script>alert(1)</script>'
            '<a href="javascript:alert(1)">böse</a><form><input></form></div>'
        )
        html = mail_html.signature(dirty)
        for gone in (
            "<img",
            "<script",
            "javascript:",
            "<form",
            "<input",
            "class=",
            "id=",
            "position",
        ):
            self.assertNotIn(gone, html)
        self.assertIn('style="color:red"', html)
        self.assertNotIn("onclick", mail_html.signature(ISARTEC_LIKE_SIGNATURE))
        self.assertNotIn("position", mail_html.signature(ISARTEC_LIKE_SIGNATURE))


class HtmlSignatureSentTests(MailBase):
    def setUp(self):
        super().setUp()
        self.mailbox.signature = ISARTEC_LIKE_SIGNATURE
        self.mailbox.save()

    def posted(self, stub, suffix):
        return json.loads([r for r in stub.requests if r.url.path.endswith(suffix)][0].content)

    def test_reply_carries_the_signature_as_html_not_as_source(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        tools.call_tool("reply_to_mail", {"mail_urn": str(self.mail().urn), "text": "Hallo\nLG"})
        comment = self.posted(stub, "/reply")["comment"]
        self.assertTrue(comment.startswith("Hallo<br>\nLG<br>\n<br>\n<table"))
        self.assertNotIn("&lt;table", comment)

    def test_plain_new_draft_becomes_html_for_an_html_signature(self):
        stub = Graph()
        tools = M365Tools(self.conn, graph=self.graph(stub))
        tools.call_tool(
            "draft_mail",
            {
                "mailbox_urn": str(self.mailbox.urn),
                "to": "a@example.com",
                "subject": "Betreff",
                "text": "Hallo <Team>\nGruß",
            },
        )
        body = self.posted(stub, "/messages")["body"]
        self.assertEqual(body["contentType"], "HTML")
        self.assertTrue(
            body["content"].startswith("Hallo &lt;Team&gt;<br>\nGruß<br>\n<br>\n<table")
        )
