"""Preview a KiGis invoice draft and send it after approval (ADR 0058)."""

import inspect
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import kigis_drafts, notices
from jeeves.orchestration.models import Notice
from jeeves.orchestration.service import OfferError
from jeeves.rules.models import Rule

UUID_A = "fc0fda3f-8660-49f0-a34e-f4d9cae1b34a"
PREVIEW_LINK = "https://s3.example.com/kigis/vorschau.pdf?sig=abc"


def ok(value):
    return ToolResult(is_error=False, texts=[json.dumps(value)])


def abrufen(empfaenger=("buchhaltung@kunde.example",), status="entwurf"):
    return ok(
        {
            "beleg": {"id": UUID_A, "status": status, "typ": "rechnung", "nummer": None},
            "versand": {
                "empfaenger": list(empfaenger),
                "bcc": ["kopie@perculasoft.example"],
                "betreff": "Rechnung {nummer}",
                "text": "Sehr geehrte Damen und Herren,\n\nanbei die Rechnung {nummer}.",
            },
        }
    )


class FakeClient:
    """Answers per tool name; records every call."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.answers[name]


class SendTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp/"}
        )
        sync_tools(
            self.conn,
            [ToolSpec("belege_suchen"), ToolSpec("beleg_vorschau"), ToolSpec("beleg_abrufen")]
            + [ToolSpec("beleg_senden")],
            on_behalf_of=self.user,
        )
        self.notice = Notice.objects.create(
            source="kigis-drafts",
            key=UUID_A,
            title="Rechnungsentwurf · GDS CRYPTO SERVICES GmbH",
            detail="vom 01.12.2026 · 27,31 €",
            data={"partner": "GDS CRYPTO SERVICES GmbH"},
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        self.client.force_login(self.user)

    def classify(self, **overrides):
        values = {
            "belege_suchen": "read",
            "beleg_vorschau": "read",
            "beleg_abrufen": "read",
            "beleg_senden": "write",
        } | overrides
        for tool in Tool.objects.filter(connection=self.conn):
            classify_tool(tool, values[tool.name], by_user=self.user)

    def run_with(self, answers, func, *args, **kwargs):
        client = FakeClient(answers)
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return func(*args, **kwargs), client

    def prepare(self, answer=None):
        return self.run_with(
            {"beleg_abrufen": answer or abrufen()},
            kigis_drafts.prepare_send,
            self.notice,
            by_user=self.user,
        )

    # Preview

    def test_preview_redirects_to_fresh_kigis_link(self):
        self.classify()
        response, client = self.run_with(
            {"beleg_vorschau": ok({"link": PREVIEW_LINK, "vorschau": True})},
            self.client.post,
            reverse("web:notice_preview", args=[self.notice.pk]),
        )
        self.assertRedirects(response, PREVIEW_LINK, fetch_redirect_response=False)
        self.assertEqual(client.calls, [("beleg_vorschau", {"beleg_id": UUID_A})])

    def test_preview_accepts_a_long_presigned_link(self):
        # A presigned S3 URL with content disposition and type is longer than 500 characters.
        self.classify()
        link = (
            "https://s3.example.com/kigis/vorschau/"
            + "a" * 36
            + "/Rechnung-Entwurf.pdf?response-content-disposition=inline%3B%20filename%3D%22"
            + "Rechnung-Entwurf.pdf%22&response-content-type=application%2Fpdf"
            + "&X-Amz-Credential="
            + "b" * 300
            + "&X-Amz-Signature="
            + "c" * 64
        )
        self.assertGreater(len(link), 500)
        response, _client = self.run_with(
            {"beleg_vorschau": ok({"link": link, "vorschau": True})},
            self.client.post,
            reverse("web:notice_preview", args=[self.notice.pk]),
        )
        self.assertRedirects(response, link, fetch_redirect_response=False)

    def test_preview_needs_a_read_classified_tool(self):
        self.classify(beleg_vorschau="write")
        with self.assertRaises(OfferError):
            self.run_with({}, kigis_drafts.preview_url, self.notice, by_user=self.user)

    def test_preview_refuses_unsafe_link(self):
        self.classify()
        with self.assertRaises(OfferError):
            self.run_with(
                {"beleg_vorschau": ok({"link": "javascript:alert(1)"})},
                kigis_drafts.preview_url,
                self.notice,
                by_user=self.user,
            )

    # Prepare and send

    def test_prepare_creates_one_category_c_proposal_from_the_notice(self):
        self.classify()
        proposal, client = self.prepare()
        self.assertEqual(client.calls, [("beleg_abrufen", {"beleg_id": UUID_A})])
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(proposal.run_urn, str(self.notice.urn))
        (action,) = proposal.actions
        self.assertEqual(action["tool"], "beleg_senden")
        self.assertEqual(
            action["arguments"],
            {
                "beleg_id": UUID_A,
                "bestaetigt": True,
                "betreff": "Rechnung {nummer}",
                "text": "Sehr geehrte Damen und Herren,\n\nanbei die Rechnung {nummer}.",
            },
        )
        self.assertEqual(action["shown"]["to"], ["buchhaltung@kunde.example"])
        self.assertIn("buchhaltung@kunde.example", proposal.summary)
        # The notice steps back: the proposal is the one entry under "Braucht dich".
        self.assertEqual(notices.open_notices(self.user).count(), 0)
        with self.assertRaises(OfferError):
            self.prepare()

    def test_no_rule_lowers_the_category(self):
        Rule.objects.create(
            name="Alles A", skill="*", conditions=[], effect={"category": "A"}, enabled=True
        )
        self.classify()
        proposal, _client = self.prepare()
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)

    def test_no_recipient_means_no_proposal(self):
        self.classify()
        with self.assertRaises(OfferError) as caught:
            self.prepare(abrufen(empfaenger=()))
        self.assertEqual(caught.exception.reason, "no_recipient")
        self.assertFalse(Proposal.objects.exists())

    def test_finalised_document_is_not_proposed(self):
        self.classify()
        with self.assertRaises(OfferError):
            self.prepare(abrufen(status="festgeschrieben"))

    def test_send_tool_must_be_classified_write(self):
        self.classify(beleg_senden="read")
        with self.assertRaises(OfferError):
            self.prepare()

    def test_only_draft_notices(self):
        self.classify()
        self.notice.source = "kigis-invoices"
        with self.assertRaises(OfferError):
            self.prepare()

    def test_approval_sends_through_kigis_with_the_notices_id(self):
        self.classify()
        proposal, _client = self.prepare()
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Versand aus KiGis")
        self.assertContains(page, "buchhaltung@kunde.example")
        self.assertContains(page, "kopie@perculasoft.example")
        self.assertContains(page, reverse("web:notice_preview", args=[self.notice.pk]))
        response, client = self.run_with(
            {"beleg_senden": ok({"id": UUID_A, "empfaenger": ["buchhaltung@kunde.example"]})},
            self.client.post,
            reverse("web:proposal_kigis_send", args=[proposal.pk]),
            {
                "send": "1",
                "fingerprint": proposal.fingerprint,
                "betreff": "Rechnung {nummer}",
                "text": "Sehr geehrte Damen und Herren,\n\nanbei die Rechnung {nummer}.",
            },
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(client.calls[0][0], "beleg_senden")
        self.assertEqual(client.calls[0][1]["beleg_id"], UUID_A)
        self.assertNotIn("shown", client.calls[0][1])
        self.assertEqual(ActionExecution.objects.get(proposal=proposal).status, "ok")

    def test_mail_is_edited_in_place_and_sent_as_left(self):
        self.classify()
        proposal, _client = self.prepare()
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, 'name="betreff"')
        self.assertContains(page, "Freigeben und senden")
        self.assertNotContains(page, reverse("web:proposal_approve", args=[proposal.pk]))
        url = reverse("web:proposal_kigis_send", args=[proposal.pk])
        self.client.post(
            url, {"betreff": "Deine Rechnung {nummer}", "text": "Hallo Karl,\n\nanbei."}
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(proposal.actions[0]["arguments"]["betreff"], "Deine Rechnung {nummer}")
        self.assertEqual(proposal.actions[0]["arguments"]["beleg_id"], UUID_A)
        _response, client = self.run_with(
            {"beleg_senden": ok({"id": UUID_A})},
            self.client.post,
            url,
            {
                "send": "1",
                "fingerprint": proposal.fingerprint,
                "betreff": "Deine Rechnung {nummer}",
                "text": "Hallo Karl,\n\nanbei die Rechnung.\n\nViele Grüße",
            },
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        sent = client.calls[0][1]
        self.assertEqual(sent["text"], "Hallo Karl,\n\nanbei die Rechnung.\n\nViele Grüße")
        self.assertEqual((sent["beleg_id"], sent["bestaetigt"]), (UUID_A, True))

    def test_stale_page_does_not_send(self):
        self.classify()
        proposal, _client = self.prepare()
        _response, client = self.run_with(
            {},
            self.client.post,
            reverse("web:proposal_kigis_send", args=[proposal.pk]),
            {"send": "1", "fingerprint": "old", "betreff": "x", "text": "y"},
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(client.calls, [])

    def test_empty_mail_is_refused(self):
        self.classify()
        proposal, _client = self.prepare()
        with self.assertRaises(OfferError):
            kigis_drafts.edit_mail(proposal, by_user=self.user, subject="x", text="  ")

    def test_rejected_proposal_brings_the_notice_back(self):
        self.classify()
        proposal, _client = self.prepare()
        self.client.post(reverse("web:proposal_reject", args=[proposal.pk]))
        self.assertEqual(notices.open_notices(self.user).count(), 1)
        # And a new proposal can be prepared.
        self.assertEqual(self.prepare()[0].category, "C")

    def test_notice_shows_preview_and_send_buttons(self):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, reverse("web:notice_preview", args=[self.notice.pk]))
        self.assertContains(home, reverse("web:notice_send", args=[self.notice.pk]))
        self.assertContains(home, "Festschreiben und senden")

    def test_send_view_redirects_to_proposal(self):
        self.classify()
        response, _client = self.run_with(
            {"beleg_abrufen": abrufen()},
            self.client.post,
            reverse("web:notice_send", args=[self.notice.pk]),
        )
        proposal = Proposal.objects.get()
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))

    def test_other_users_notice_is_refused(self):
        other = get_user_model().objects.create_user("other")
        self.notice.on_behalf_of = other
        self.notice.save()
        response = self.client.post(reverse("web:notice_send", args=[self.notice.pk]))
        self.assertEqual(response.status_code, 404)


class KigisSendContract(SimpleTestCase):
    """Sending a KiGis invoice is always C, its target comes from the notice and no model is
    involved (ADR 0058). Never removed."""

    def test_category_is_fixed_c(self):
        self.assertEqual(kigis_drafts.CATEGORY, "C")
        self.assertIn("category=CATEGORY", inspect.getsource(kigis_drafts.prepare_send))

    def test_no_model_and_no_recipient_argument(self):
        source = inspect.getsource(kigis_drafts)
        self.assertNotIn("gateway", source)
        self.assertNotIn('"empfaenger":', source)  # Jeeves never passes a recipient
