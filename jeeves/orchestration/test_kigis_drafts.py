"""KiGis invoice drafts under "Braucht dich" (ADR 0054)."""

import inspect
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import dashboard, notices
from jeeves.orchestration.models import Notice

DRAFTS = next(w for w in notices.WATCHES if w.source == "kigis-drafts")
UUID_A = "fc0fda3f-8660-49f0-a34e-f4d9cae1b34a"
UUID_B = "14981d7b-6e84-4f71-be75-1b51397bd3be"


def draft(beleg_id=UUID_A, **extra):
    return {
        "id": beleg_id,
        "typ": "rechnung",
        "status": "entwurf",
        "import_status": None,
        "nummer": None,
        "belegdatum": "2026-12-01",
        "faellig_am": None,
        "partner": {"id": "p1", "name": "GDS CRYPTO SERVICES"},
        "projekt": None,
        "vertrag": {"id": "v1", "nummer": "V-0003"},
        "betreff": "Hosting Dezember",
        "summe_netto": 22.95,
        "summe_brutto": 27.31,
        "waehrung": "EUR",
        "offen": False,
        "zahlstatus": None,
        **extra,
    }


def answer(entries, cursor=None):
    return ToolResult(
        is_error=False,
        texts=[json.dumps({"eintraege": entries, "naechster_cursor": cursor})],
    )


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ParserTests(SimpleTestCase):
    conn = Connection(slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp/"})

    def test_draft_names_customer_date_amount_and_links_to_kigis(self):
        data = notices.parse_kigis_draft(draft(), self.conn)
        self.assertEqual(data.key, UUID_A)
        self.assertEqual(data.title, "Rechnungsentwurf · GDS CRYPTO SERVICES")
        self.assertEqual(data.reason, "Entwurf")
        self.assertEqual(
            data.detail, "vom 01.12.2026 · 27,31 € · Vertrag V-0003 · Hosting Dezember"
        )
        self.assertEqual(
            data.url, f"https://kigis.example.com/admin/verkauf/beleg/{UUID_A}/change/"
        )
        self.assertEqual(data.data["amount"], "27.31")
        self.assertEqual(data.data["contract"], "V-0003")

    def test_import_to_check_says_so(self):
        data = notices.parse_kigis_draft(draft(import_status="zu_pruefen", nummer="RE0070"), None)
        self.assertEqual(data.reason, "Import prüfen")
        self.assertEqual(data.title, "RE0070 · GDS CRYPTO SERVICES")
        self.assertEqual(data.url, "")  # no connection, no link

    def test_large_amount_is_grouped(self):
        data = notices.parse_kigis_draft(draft(summe_brutto=12345.5, vertrag=None), None)
        self.assertIn("12.345,50 €", data.detail)
        self.assertNotIn("Vertrag", data.detail)

    def test_only_invoice_drafts_with_a_safe_id(self):
        self.assertIsNone(notices.parse_kigis_draft(draft(beleg_id="../x"), None))
        self.assertIsNone(notices.parse_kigis_draft(draft(status="festgeschrieben"), None))
        self.assertIsNone(notices.parse_kigis_draft(draft(typ="angebot"), None))

    def test_arguments_are_built_by_code(self):
        self.assertEqual(
            DRAFTS.arguments(self.conn), {"typ": "rechnung", "status": "entwurf", "limit": 100}
        )


class NeedsYouTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp/"}
        )
        sync_tools(self.conn, [ToolSpec(DRAFTS.tool)], on_behalf_of=self.user)

    def classify(self, value="read"):
        for tool in Tool.objects.filter(connection=self.conn):
            classify_tool(tool, value, by_user=self.user)

    def poll(self, result):
        client = FakeClient(result)
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = notices.poll_watch(DRAFTS, on_behalf_of=self.user)
        return outcome, client

    def test_unclassified_tool_is_not_called(self):
        outcome, client = self.poll(answer([draft()]))
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])

    def test_draft_counts_as_needs_you_until_kigis_finalises_it(self):
        self.classify()
        outcome, client = self.poll(answer([draft(), draft(UUID_B)]))
        self.assertEqual(outcome, (2, 0))
        self.assertEqual(client.calls[0][1]["status"], "entwurf")
        self.assertEqual(notices.open_notices(self.user).count(), 2)
        self.assertEqual(dashboard.core(self.user)["needs"], 2)
        # Finalised in KiGis: no longer listed as a draft, the notice resolves.
        self.assertEqual(self.poll(answer([draft(UUID_B)]))[0], (0, 1))
        self.assertEqual(
            list(notices.open_notices(self.user).values_list("key", flat=True)), [UUID_B]
        )

    def test_drafts_stay_off_the_kigis_tile(self):
        self.classify()
        self.poll(answer([draft()]))
        tile = dashboard.kigis(self.user)
        self.assertEqual(tile["invoice_count"], 0)

    def test_failed_call_keeps_the_notice(self):
        self.classify()
        self.poll(answer([draft()]))
        self.poll(ToolResult(is_error=True, texts=["boom"]))
        self.assertEqual(notices.open_notices(self.user).count(), 1)

    def test_shown_under_needs_you_and_can_be_hidden(self):
        self.classify()
        self.poll(answer([draft()]))
        self.client.force_login(self.user)
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, "Rechnungsentwurf · GDS CRYPTO SERVICES")
        self.assertContains(home, "Hinweis aus KiGis Rechnungsentwürfe")
        notice = Notice.objects.get(source="kigis-drafts")
        self.assertContains(home, reverse("web:notice_discard", args=[notice.pk]))
        self.assertContains(home, "Ausblenden")

        self.client.post(reverse("web:notice_discard", args=[notice.pk]))
        self.assertEqual(notices.open_notices(self.user).count(), 0)
        # Still a draft in KiGis: stays hidden.
        self.poll(answer([draft()]))
        self.assertEqual(notices.open_notices(self.user).count(), 0)

    def test_other_users_notice_cannot_be_hidden(self):
        notice = Notice.objects.create(
            source="kigis-drafts",
            key=UUID_A,
            title="Fremd",
            on_behalf_of=get_user_model().objects.create_user("other"),
            last_seen_at=timezone.now(),
        )
        self.client.force_login(self.user)
        response = self.client.post(reverse("web:notice_discard", args=[notice.pk]))
        self.assertEqual(response.status_code, 404)


class KigisDraftsAreOnlyPointersContract(SimpleTestCase):
    """A draft notice points to KiGis; Jeeves never finalises or sends (ADR 0054). Never removed."""

    def test_draft_watch_needs_you_on_a_read_tool(self):
        self.assertTrue(DRAFTS.needs_you)
        self.assertNotIn(DRAFTS.source, notices.BOARD_SOURCES)
        self.assertEqual((DRAFTS.connection, DRAFTS.tool), ("kigis", "belege_suchen"))

    def test_no_write_tool_is_named(self):
        source = inspect.getsource(notices)
        for tool in ("beleg_festschreiben", "beleg_senden", "beleg_verwerfen"):
            self.assertNotIn(tool, source)
