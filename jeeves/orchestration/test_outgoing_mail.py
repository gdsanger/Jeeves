"""Mails Christian asks for in a chat, sent through Jeeves from the right mailbox (ADR 0074)."""

import json

from django.urls import reverse

from jeeves.approvals import service as approvals
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import matters, outgoing_mail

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
