"""Mails Christian asks for in a chat, sent through Jeeves from the right mailbox (ADR 0074)."""

import base64
import json
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import m365
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import ATTACHMENT_TOOLS, TARGET_ARGS, M365Tools
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import matters, outgoing_mail
from jeeves.storage.models import Upload

from .test_mail import Graph, MailBase


class Base(MailBase):
    def setUp(self):
        super().setUp()
        # MailBase: m365 / ca@example.org, context perculasoft, with signature.
        self.private = Mailbox.objects.create(
            connection=self.conn, address="privat@example.org", contexts=["privat"]
        )
        self.gds_conn = Connection.objects.create(
            name="GDS", slug="m365gds", kind="m365", config={"tenant_id": "g", "client_id": "c"}
        )
        self.gds_conn.set_secret("s")
        self.gds_conn.save()
        self.gds = Mailbox.objects.create(
            connection=self.gds_conn, address="ca@gds.example", contexts=["gds"]
        )
        for connection in (self.conn, self.gds_conn):
            sync_connection_tools(connection, on_behalf_of=self.user)

    def propose(self, **kw):
        values = {"by_user": self.user, "kind": "new", "text": "Hallo Sarah"}
        values.update(kw)
        return outgoing_mail.propose(**values)

    def error(self, **kw):
        with self.assertRaises(outgoing_mail.OutgoingError) as caught:
            self.propose(**kw)
        return caught.exception


class SenderTests(Base):
    def test_context_picks_the_one_mailbox_with_that_label(self):
        proposal = self.propose(to="sarah@example.org", subject="Termin", context="GDS")
        action = proposal.actions[0]
        self.assertEqual(action["connection"], "m365gds")
        self.assertEqual(action["tool"], "send_mail")
        self.assertEqual(action["arguments"]["mailbox_urn"], str(self.gds.urn))
        self.assertEqual(action["shown"]["from"], "ca@gds.example")
        self.assertEqual(proposal.contexts, ["gds"])

    def test_named_sender_wins_and_must_be_known(self):
        proposal = self.propose(to="a@example.org", subject="x", sender="PRIVAT@example.org")
        self.assertEqual(proposal.actions[0]["arguments"]["mailbox_urn"], str(self.private.urn))
        error = self.error(to="a@example.org", subject="x", sender="fremd@example.org")
        self.assertEqual(error.reason, "unknown_sender")
        self.assertEqual(len(error.candidates), 3)

    def test_without_sender_or_context_jeeves_asks_instead_of_guessing(self):
        error = self.error(to="a@example.org", subject="x")
        self.assertEqual(error.reason, "no_sender")
        self.assertEqual(
            {c["address"] for c in error.candidates},
            {"ca@example.org", "privat@example.org", "ca@gds.example"},
        )
        self.assertFalse(Proposal.objects.exists())

    def test_ambiguous_or_unknown_context_is_an_error(self):
        Mailbox.objects.create(
            connection=self.gds_conn, address="info@gds.example", contexts=["gds"]
        )
        self.assertEqual(
            self.error(to="a@example.org", subject="x", context="gds").reason, "ambiguous"
        )
        self.assertEqual(
            self.error(to="a@example.org", subject="x", context="isartec").reason, "no_match"
        )

    def test_a_named_sender_that_contradicts_the_context_is_refused(self):
        error = self.error(
            to="a@example.org", subject="x", sender="ca@gds.example", context="privat"
        )
        self.assertEqual(error.reason, "conflict")

    def test_matter_labels_choose_the_mailbox(self):
        matter = matters.create("Verrechnung", by_user=self.user, contexts=["perculasoft"])
        proposal = self.propose(to="a@example.org", subject="x", matter_id=matter.pk)
        self.assertEqual(proposal.actions[0]["arguments"]["mailbox_urn"], str(self.mailbox.urn))

    def test_disabled_mailboxes_are_no_senders(self):
        self.gds.enabled = False
        self.gds.save()
        self.assertEqual(
            self.error(to="a@example.org", subject="x", context="gds").reason, "no_match"
        )


class KindTests(Base):
    def test_reply_goes_from_the_mails_mailbox_to_its_sender(self):
        mail = self.mail()
        proposal = self.propose(kind="reply", mail_urn=str(mail.urn), text="Danke!")
        action = proposal.actions[0]
        self.assertEqual(action["tool"], "reply_to_mail")
        self.assertEqual(action["arguments"], {"mail_urn": str(mail.urn), "text": "Danke!"})
        self.assertEqual(action["shown"]["to"], "lieferant@example.com")
        self.assertEqual(action["shown"]["subject"], "Re: Rechnung 42")
        self.assertEqual(action["target_args"], ["mail_urn"])

    def test_reply_to_someone_else_or_from_another_mailbox_is_refused(self):
        mail = self.mail()
        urn = str(mail.urn)
        self.assertEqual(
            self.error(kind="reply", mail_urn=urn, to="anders@example.org").reason,
            "reply_recipient",
        )
        self.assertEqual(
            self.error(kind="reply", mail_urn=urn, sender="ca@gds.example").reason, "conflict"
        )
        self.assertEqual(self.error(kind="reply", mail_urn=urn, context="gds").reason, "conflict")
        self.assertEqual(self.error(kind="reply").reason, "unknown_mail")

    def test_forward_to_one_recipient(self):
        mail = self.mail()
        proposal = self.propose(kind="forward", mail_urn=str(mail.urn), to="steuer@example.org")
        action = proposal.actions[0]
        self.assertEqual(action["tool"], "send_forward")
        self.assertEqual(
            action["arguments"],
            {"mail_urn": str(mail.urn), "to": "steuer@example.org", "comment": "Hallo Sarah"},
        )
        self.assertEqual(action["target_args"], ["mail_urn", "to"])
        self.assertEqual(action["shown"]["subject"], "WG: Rechnung 42")

    def test_new_mail_needs_recipient_subject_and_text(self):
        self.assertEqual(self.error(to="kaputt", subject="x", context="gds").reason, "recipient")
        self.assertEqual(self.error(to="a@example.org", context="gds").reason, "subject")
        self.assertEqual(
            self.error(to="a@example.org", subject="x", context="gds", text=" ").reason, "empty"
        )

    def test_tool_missing_in_the_catalogue_is_named(self):
        Tool.objects.filter(connection=self.gds_conn, name="send_mail").delete()
        error = self.error(to="a@example.org", subject="x", context="gds")
        self.assertEqual(error.reason, "unknown_tool")


class ProposalContract(Base):
    """A chat mail is always a category C proposal; nothing is sent before a person approves."""

    def test_proposal_is_c_pending_and_nothing_ran(self):
        proposal = self.propose(to="a@example.org", subject="x", context="gds")
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertFalse(ActionExecution.objects.exists())

    def test_the_same_call_twice_makes_one_proposal(self):
        first = self.propose(to="a@example.org", subject="x", context="gds")
        second = self.propose(to="a@example.org", subject="x", context="gds")
        self.assertEqual(first.pk, second.pk)
        third = self.propose(to="a@example.org", subject="y", context="gds")
        self.assertNotEqual(first.pk, third.pk)


class SendAfterApprovalTests(Base):
    def setUp(self):
        super().setUp()
        for name in ("send_mail", "send_forward"):
            classify_tool(
                Tool.objects.get(connection=self.conn, name=name), "write", by_user=self.user
            )
        self.stub = Graph()

    def send(self, proposal):
        factory = lambda connection: M365Tools(connection, graph=self.graph(self.stub))  # noqa: E731
        proposal.status = Proposal.Status.APPROVED
        proposal.save(update_fields=["status"])
        return approvals.execute(proposal, client_factory=factory)

    def test_new_mail_is_sent_with_signature_and_kept_in_sent_items(self):
        proposal = self.send(
            self.propose(to="sarah@example.org", subject="Termin", context="perculasoft")
        )
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        posted = [r for r in self.stub.requests if r.url.path.endswith("/sendMail")]
        self.assertEqual(len(posted), 1)
        self.assertIn("/users/ca@example.org/sendMail", posted[0].url.path)
        body = json.loads(posted[0].content)
        self.assertTrue(body["saveToSentItems"])
        self.assertEqual(body["message"]["subject"], "Termin")
        self.assertEqual(
            body["message"]["body"]["content"], "Hallo Sarah\n\nViele Grüße\nChristian"
        )
        self.assertEqual(
            body["message"]["toRecipients"], [{"emailAddress": {"address": "sarah@example.org"}}]
        )

    def test_forward_is_sent_once(self):
        mail = self.mail()
        proposal = self.send(
            self.propose(kind="forward", mail_urn=str(mail.urn), to="steuer@example.org")
        )
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        posted = [r for r in self.stub.requests if r.url.path.endswith("/messages/m1/forward")]
        self.assertEqual(len(posted), 1)
        body = json.loads(posted[0].content)
        self.assertEqual(
            body["toRecipients"], [{"emailAddress": {"address": "steuer@example.org"}}]
        )
        self.assertIn("Viele Grüße", body["comment"])
        with self.assertRaises(approvals.ProposalError):  # executed: never again
            approvals.execute(proposal)
        self.assertEqual(len([r for r in self.stub.requests if r.url.path.endswith("/forward")]), 1)


class NewMailInTheAppTests(Base):
    """ "Neue Mail" on the dashboard (ADR 0077): the same proposal as from the chat."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def post(self, **kw):
        data = {
            "sender": str(self.private.urn),
            "to": "sarah@example.org",
            "subject": "Termin",
            "text": "Hallo Sarah",
        }
        data.update(kw)
        return self.client.post(reverse("web:mail_new"), data)

    def test_form_lists_the_sender_mailboxes(self):
        response = self.client.get(reverse("web:mail_new"))
        self.assertContains(response, "privat@example.org")
        self.assertContains(response, "ca@gds.example")
        self.assertContains(response, "Postfach wählen")

    def test_creates_a_pending_c_proposal_from_the_chosen_mailbox(self):
        response = self.post()
        proposal = Proposal.objects.get()
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        action = proposal.actions[0]
        self.assertEqual(action["tool"], "send_mail")
        self.assertEqual(action["arguments"]["mailbox_urn"], str(self.private.urn))
        self.assertEqual(action["arguments"]["to"], "sarah@example.org")
        self.assertTrue(proposal.summary.startswith("In der App geschrieben"))
        self.assertFalse(ActionExecution.objects.exists())

    def test_no_mailbox_chosen_or_bad_recipient_stays_on_the_form(self):
        self.assertEqual(self.post(sender="").status_code, 400)
        self.assertEqual(self.post(to="kein-mail").status_code, 400)
        response = self.post(sender="jeeves:mailbox:999")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Proposal.objects.exists())

    def test_missing_tool_is_explained(self):
        Tool.objects.filter(connection=self.conn, name="send_mail").delete()
        response = self.post()
        self.assertContains(response, "noch nicht eingerichtet", status_code=400)
        self.assertFalse(Proposal.objects.exists())

    def test_unknown_origin_is_refused(self):
        error = self.error(to="a@example.org", subject="x", context="privat", origin="mcp")
        self.assertEqual(error.reason, "origin")

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("web:mail_new")).status_code, 302)


class AttachmentTests(SendAfterApprovalTests):
    """Files a person attaches to a mail before approving it (ADR 0098)."""

    def setUp(self):
        super().setUp()
        classify_tool(
            Tool.objects.get(connection=self.conn, name="reply_to_mail"), "write", by_user=self.user
        )
        self.client.force_login(self.user)

    def new_mail(self):
        return self.propose(to="sarah@example.org", subject="Beleg", context="perculasoft")

    def upload(self, proposal, *files, fingerprint=None):
        return self.client.post(
            reverse("web:proposal_files", args=[proposal.pk]),
            {
                "action_index": "0",
                "fingerprint": fingerprint or proposal.fingerprint,
                "files": list(files),
            },
        )

    def attach(self, proposal, *files):
        response = self.upload(proposal, *files)
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))
        proposal.refresh_from_db()
        return proposal

    def file(self, name="beleg.pdf", data=b"%PDF-1.4 beleg"):
        return SimpleUploadedFile(name, data, content_type="application/pdf")

    def test_attaching_stores_the_file_and_puts_only_a_marker_into_the_action(self):
        proposal = self.new_mail()
        before = proposal.fingerprint
        proposal = self.attach(proposal, self.file(), self.file("quittung.txt", b"bezahlt"))
        action = proposal.actions[0]
        uploads = {u.original_name: u for u in Upload.objects.all()}
        self.assertEqual(
            action["arguments"]["attachments"],
            [
                {"name": "beleg.pdf", "file": {"$file": str(uploads["beleg.pdf"].urn)}},
                {"name": "quittung.txt", "file": {"$file": str(uploads["quittung.txt"].urn)}},
            ],
        )
        self.assertIn("attachments", action["target_args"])
        self.assertNotEqual(proposal.fingerprint, before)  # an older view can no longer approve
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "beleg.pdf")
        self.assertContains(page, "quittung.txt")

    def test_the_same_file_twice_is_attached_once(self):
        proposal = self.attach(self.new_mail(), self.file())
        proposal = self.attach(proposal, self.file())
        self.assertEqual(len(proposal.actions[0]["arguments"]["attachments"]), 1)

    def test_new_mail_is_sent_with_the_attached_files(self):
        proposal = self.send(self.attach(self.new_mail(), self.file()))
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        posted = [r for r in self.stub.requests if r.url.path.endswith("/sendMail")]
        message = json.loads(posted[0].content)["message"]
        self.assertEqual(
            message["attachments"],
            [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": "beleg.pdf",
                    "contentType": "application/pdf",
                    "contentBytes": base64.b64encode(b"%PDF-1.4 beleg").decode(),
                }
            ],
        )
        execution = proposal.executions.get()
        self.assertEqual(execution.output["attachments"], ["beleg.pdf"])
        self.assertNotIn("contentBytes", json.dumps(proposal.actions))  # bytes never stored

    def test_reply_and_forward_carry_the_files(self):
        mail = self.mail()
        reply = self.attach(self.propose(kind="reply", mail_urn=str(mail.urn)), self.file())
        self.assertEqual(self.send(reply).status, Proposal.Status.EXECUTED)
        posted = [r for r in self.stub.requests if r.url.path.endswith("/messages/m1/reply")]
        body = json.loads(posted[0].content)
        self.assertEqual(set(body), {"comment", "message"})
        self.assertEqual(body["message"]["attachments"][0]["name"], "beleg.pdf")

        forward = self.propose(kind="forward", mail_urn=str(mail.urn), to="steuer@example.org")
        forward = self.attach(forward, self.file("anlage.txt", b"anlage"))
        self.assertEqual(self.send(forward).status, Proposal.Status.EXECUTED)
        posted = [r for r in self.stub.requests if r.url.path.endswith("/messages/m1/forward")]
        body = json.loads(posted[0].content)
        self.assertEqual(
            body["toRecipients"], [{"emailAddress": {"address": "steuer@example.org"}}]
        )
        self.assertEqual(body["message"]["attachments"][0]["name"], "anlage.txt")

    def test_a_file_can_be_removed_again(self):
        proposal = self.attach(self.new_mail(), self.file(), self.file("b.txt", b"b"))
        response = self.client.post(
            reverse("web:proposal_files", args=[proposal.pk]),
            {"action_index": "0", "fingerprint": proposal.fingerprint, "remove": "0"},
        )
        self.assertEqual(response.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(
            [f["name"] for f in proposal.actions[0]["arguments"]["attachments"]], ["b.txt"]
        )
        proposal = approvals.detach_file(
            proposal,
            by_user=self.user,
            action_index=0,
            position=0,
            expected_fingerprint=proposal.fingerprint,
        )
        self.assertNotIn("attachments", proposal.actions[0]["arguments"])
        self.assertNotIn("attachments", proposal.actions[0]["target_args"])
        self.assertEqual(Upload.objects.count(), 2)  # the stored files stay

    @override_settings(JEEVES_MAIL_ATTACHMENT_MAX_BYTES=10)
    def test_too_large_together_is_refused_and_nothing_attached(self):
        proposal = self.new_mail()
        self.upload(proposal, self.file("a.txt", b"123456"), self.file("b.txt", b"789012"))
        proposal.refresh_from_db()
        self.assertNotIn("attachments", proposal.actions[0]["arguments"])

    def test_a_stale_view_or_a_decided_proposal_cannot_attach(self):
        proposal = self.new_mail()
        self.upload(proposal, self.file(), fingerprint="alt")
        proposal.refresh_from_db()
        self.assertNotIn("attachments", proposal.actions[0]["arguments"])
        proposal.status = Proposal.Status.REJECTED
        proposal.save(update_fields=["status"])
        with self.assertRaises(approvals.ProposalError):
            approvals.attach_files(
                proposal,
                by_user=self.user,
                action_index=0,
                uploads=list(Upload.objects.all()),
                expected_fingerprint=proposal.fingerprint,
            )

    def test_only_mails_sent_at_once_take_files(self):
        self.assertTrue(approvals.can_attach(self.new_mail().actions[0]))
        draft = {
            "connection": self.conn.slug,
            "tool": "draft_mail",
            "arguments": {"text": "x"},
        }
        self.assertFalse(approvals.can_attach(draft))
        self.assertFalse(approvals.can_attach({"connection": "agira", "tool": "send_mail"}))

    def test_new_mail_in_the_app_with_files(self):
        response = self.client.post(
            reverse("web:mail_new"),
            {
                "sender": str(self.private.urn),
                "to": "sarah@example.org",
                "subject": "Termin",
                "text": "Hallo Sarah",
                "files": [self.file()],
            },
        )
        proposal = Proposal.objects.get()
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))
        self.assertEqual(proposal.actions[0]["arguments"]["attachments"][0]["name"], "beleg.pdf")

    def editor(self, proposal, url="web:proposal_mail_body", **data):
        return self.client.post(
            reverse(url, args=[proposal.pk]),
            {
                "action_index": "0",
                "fingerprint": proposal.fingerprint,
                "html": "Hallo Sarah,<br>anbei der Beleg.",
                **data,
            },
        )

    def test_the_file_picker_sits_in_the_editor_form(self):
        """A file picked next to the text must travel with "Speichern und freigeben": the
        picker is part of the editor's form, not a second form a person may forget to send."""
        proposal = self.new_mail()
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        start = page.index('class="mail-editor-form"')
        form = page[page.rindex("<form", 0, start) : page.index("</form>", start)]
        self.assertIn('enctype="multipart/form-data"', form)
        self.assertIn('type="file" name="files"', form)
        self.assertIn(reverse("web:proposal_files", args=[proposal.pk]), form)

    def test_save_and_approve_attaches_the_picked_file_before_approving(self):
        proposal = self.new_mail()
        seen = {}

        def approve(proposal, **kw):
            seen["arguments"] = proposal.actions[0]["arguments"]
            seen["fingerprint"] = kw["expected_fingerprint"] == proposal.fingerprint
            return proposal

        with mock.patch.object(approvals, "approve", side_effect=approve):
            response = self.editor(proposal, approve="1", files=[self.file()])
        self.assertRedirects(
            response, reverse("web:proposal", args=[proposal.pk]), fetch_redirect_response=False
        )
        self.assertEqual(seen["arguments"]["attachments"][0]["name"], "beleg.pdf")
        self.assertIn("anbei der Beleg", seen["arguments"]["text"])
        self.assertTrue(seen["fingerprint"])

    def test_save_without_approving_keeps_text_and_file(self):
        proposal = self.new_mail()
        self.editor(proposal, save="1", files=[self.file()])
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(proposal.actions[0]["arguments"]["attachments"][0]["name"], "beleg.pdf")
        self.assertIn("anbei der Beleg", proposal.actions[0]["arguments"]["text"])

    @override_settings(JEEVES_MAIL_ATTACHMENT_MAX_BYTES=5)
    def test_a_refused_file_stops_the_approval(self):
        proposal = self.new_mail()
        with mock.patch.object(approvals, "approve") as approve:
            self.editor(proposal, approve="1", files=[self.file()])
        approve.assert_not_called()
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertNotIn("attachments", proposal.actions[0]["arguments"])

    def test_attach_button_in_the_editor_keeps_the_typed_text(self):
        proposal = self.new_mail()
        response = self.editor(proposal, url="web:proposal_files", files=[self.file()])
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))
        proposal.refresh_from_db()
        arguments = proposal.actions[0]["arguments"]
        self.assertEqual(arguments["attachments"][0]["name"], "beleg.pdf")
        self.assertIn("anbei der Beleg", arguments["text"])


class AttachmentContract(Base):
    """``attachments`` is a target argument: a skill's model never picks a stored file to send,
    and file markers inside a list are only resolved in a target argument (ADR 0098)."""

    def test_attachments_is_a_target_argument_of_every_tool_that_takes_it(self):
        for name in ATTACHMENT_TOOLS:
            self.assertIn("attachments", TARGET_ARGS[name])
            tool = Tool.objects.get(connection=self.conn, name=name)
            self.assertIn("attachments", tool.target_args)
            self.assertIn("attachments", tool.input_schema["properties"])

    def test_markers_in_a_list_outside_a_target_argument_stay_markers(self):
        marker = [{"name": "x", "file": {"$file": "jeeves:upload:1"}}]
        expanded = approvals._expand({"labels": marker}, {}, targets={"to"})
        self.assertEqual(expanded["labels"], marker)

    def test_graph_refuses_files_in_any_other_shape(self):
        client = self.graph(Graph())
        file = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": "a",
            "contentType": "text/plain",
            "contentBytes": "YQ==",
        }
        to = [{"emailAddress": {"address": "a@example.org"}}]
        for path, body in [
            # a reply with files must not name recipients of its own
            (
                "/users/a/messages/1/reply",
                {"comment": "x", "message": {"attachments": [file], "toRecipients": to}},
            ),
            ("/users/a/messages/1/reply", {"comment": "x", "message": {"attachments": []}}),
            (
                "/users/a/messages/1/forward",
                {"comment": "x", "toRecipients": to + to, "message": {"attachments": [file]}},
            ),
            (
                "/users/a/messages/1/forward",
                {"comment": "x", "toRecipients": to, "message": {"attachments": [{"x": 1}]}},
            ),
            (
                "/users/a/sendMail",
                {
                    "message": {
                        "subject": "s",
                        "body": {"contentType": "Text", "content": "x"},
                        "toRecipients": to,
                        "attachments": [file] * 11,
                    },
                    "saveToSentItems": True,
                },
            ),
        ]:
            with self.assertRaises(m365.GraphError, msg=path):
                client.write("POST", path, body)
