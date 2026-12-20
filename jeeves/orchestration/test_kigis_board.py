"""KiGis tile (ADR 0046): open invoices and KiGis tasks, read only, never "Braucht dich"."""

import inspect
import json
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import dashboard, notices
from jeeves.orchestration.models import Notice

INVOICES = next(w for w in notices.WATCHES if w.source == "kigis-invoices")
TASKS = next(w for w in notices.WATCHES if w.source == "kigis-tasks")
UUID_A = "fc0fda3f-8660-49f0-a34e-f4d9cae1b34a"
UUID_B = "14981d7b-6e84-4f71-be75-1b51397bd3be"


def invoice(beleg_id=UUID_A, number="RE0065", due=None, **extra):
    due = due or (timezone.localdate() + timedelta(days=2)).isoformat()
    return {
        "id": beleg_id,
        "typ": "rechnung",
        "status": "festgeschrieben",
        "nummer": number,
        "faellig_am": due,
        "partner": {"id": "p1", "name": "Kunde GmbH"},
        "projekt": {"id": "x1", "name": "Projekt Lager"},
        "betreff": "Abrechnung November",
        "summe_brutto": 727.4,
        "waehrung": "EUR",
        "offen": True,
        "zahlstatus": "offen",
        "offener_betrag": 727.4,
        **extra,
    }


def task(task_id="625609a3-2c8f-4f85-93c9-dda980dcaefa", number="T-0002", due=None, **extra):
    return {
        "id": task_id,
        "nummer": number,
        "titel": "Dokumente nach Serverumzug prüfen",
        "status": "in_arbeit",
        "art": "projekt",
        "prioritaet": 3,
        "faellig_am": due,
        "ueberfaellig": False,
        "projekt": {"id": "x1", "name": "Projekt Lager"},
        "partner": {"id": "p1", "name": "Kunde GmbH"},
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
    def conn(self, **config):
        return Connection(slug="kigis", kind="mcp", config=config)

    def test_invoice_becomes_notice_with_amount_and_link(self):
        data = notices.parse_kigis_invoice(
            invoice(due="2026-12-15"), self.conn(url="https://kigis.example.com/mcp/")
        )
        self.assertEqual(data.key, UUID_A)
        self.assertEqual(data.title, "RE0065 · Kunde GmbH")
        self.assertEqual(data.detail, "Abrechnung November · Projekt Lager")
        self.assertEqual(
            data.url, f"https://kigis.example.com/admin/verkauf/beleg/{UUID_A}/change/"
        )
        self.assertEqual(data.data["open_amount"], "727.40")
        self.assertEqual(data.data["due"], "2026-12-15")

    def test_web_url_wins_over_mcp_origin(self):
        conn = self.conn(url="https://mcp.example.com/mcp", web_url="https://app.example.com/")
        data = notices.parse_kigis_task(task(), conn)
        self.assertEqual(data.url, "https://app.example.com/aufgaben/T-0002/")
        self.assertEqual(data.detail, "T-0002 · Projekt Lager")

    def test_unsafe_or_unreadable_entries_are_skipped(self):
        self.assertIsNone(notices.parse_kigis_invoice(invoice(beleg_id="../x"), None))
        self.assertIsNone(notices.parse_kigis_invoice(invoice(typ="angebot"), None))
        self.assertIsNone(notices.parse_kigis_invoice(invoice(offen=False), None))
        self.assertIsNone(notices.parse_kigis_task(task(number="T-1/../x"), None))
        self.assertIsNone(notices.parse_kigis_task(task(status="erledigt"), None))
        # Without a safe base URL there is no link at all.
        self.assertEqual(notices.parse_kigis_task(task(), self.conn(url="javascript:x")).url, "")

    def test_partial_payment_keeps_open_amount(self):
        data = notices.parse_kigis_invoice(
            invoice(zahlstatus="teilbezahlt", offener_betrag=924.58, summe_brutto=1500.85), None
        )
        self.assertEqual(data.data["open_amount"], "924.58")
        self.assertEqual(data.data["payment"], "teilbezahlt")

    def test_arguments_are_built_by_code(self):
        conn = self.conn()
        self.assertEqual(INVOICES.arguments(conn), {"offen": True, "limit": 100})
        self.assertEqual(TASKS.arguments(conn), {"limit": 100, "zugewiesen": "ich"})
        self.assertEqual(TASKS.arguments(self.conn(kigis_tasks_assigned="")), {"limit": 100})

    def test_has_more_reads_the_cursor(self):
        self.assertFalse(notices.has_more(answer([]), "naechster_cursor"))
        self.assertTrue(notices.has_more(answer([], cursor="cDM="), "naechster_cursor"))
        self.assertFalse(notices.has_more(answer([], cursor="cDM="), ""))


class BoardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp/"}
        )
        sync_tools(
            self.conn, [ToolSpec(INVOICES.tool), ToolSpec(TASKS.tool)], on_behalf_of=self.user
        )

    def classify(self, value="read"):
        for tool in Tool.objects.filter(connection=self.conn):
            classify_tool(tool, value, by_user=self.user)

    def poll(self, watch, result):
        client = FakeClient(result)
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = notices.poll_watch(watch, on_behalf_of=self.user)
        return outcome, client

    def test_unclassified_tools_are_not_called(self):
        outcome, client = self.poll(INVOICES, answer([invoice()]))
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])
        self.assertFalse(dashboard.kigis(self.user)["configured"])

    def test_write_classified_tools_are_never_called(self):
        self.classify("write")
        outcome, client = self.poll(TASKS, answer([task()]))
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])

    def test_board_notices_never_count_as_needs_you(self):
        self.classify()
        self.poll(INVOICES, answer([invoice(due="2020-01-01")]))
        self.poll(TASKS, answer([task(due="2020-01-01")]))
        self.assertEqual(Notice.objects.count(), 2)
        self.assertEqual(notices.open_notices(self.user).count(), 0)
        core = dashboard.core(self.user)
        self.assertEqual(core["needs"], 0)
        self.assertEqual(core["state"], "idle")

    def test_tile_sums_and_orders_overdue_first(self):
        self.classify()
        today = timezone.localdate()
        self.poll(
            INVOICES,
            answer(
                [
                    invoice(UUID_A, "RE0065", due=(today + timedelta(days=2)).isoformat()),
                    invoice(
                        UUID_B,
                        "RE0061",
                        due=(today - timedelta(days=26)).isoformat(),
                        offener_betrag=924.58,
                    ),
                ]
            ),
        )
        tile = dashboard.kigis(self.user)
        self.assertTrue(tile["configured"])
        self.assertEqual(tile["invoice_count"], 2)
        self.assertEqual(tile["invoice_overdue"], 1)
        [eur] = tile["invoice_totals"]
        self.assertEqual((eur["currency"], eur["count"]), ("EUR", 2))
        self.assertEqual(eur["sum"], Decimal("1651.98"))
        self.assertEqual((eur["overdue_count"], eur["overdue_sum"]), (1, Decimal("924.58")))
        self.assertEqual(
            [r["notice"].data["number"] for r in tile["invoices"]], ["RE0061", "RE0065"]
        )

    def test_overdue_is_judged_against_today_not_the_snapshot(self):
        self.classify()
        self.poll(INVOICES, answer([invoice(due=timezone.localdate().isoformat())]))
        self.assertEqual(dashboard.kigis(self.user)["invoice_overdue"], 0)
        later = timezone.localdate() + timedelta(days=1)
        with mock.patch("django.utils.timezone.localdate", return_value=later):
            self.assertEqual(dashboard.kigis(self.user)["invoice_overdue"], 1)

    def test_paid_invoice_disappears(self):
        self.classify()
        self.poll(INVOICES, answer([invoice(UUID_A), invoice(UUID_B, "RE0061")]))
        self.assertEqual(self.poll(INVOICES, answer([invoice(UUID_A)]))[0], (0, 1))
        self.assertEqual(dashboard.kigis(self.user)["invoice_count"], 1)

    def test_partial_page_resolves_nothing(self):
        self.classify()
        self.poll(INVOICES, answer([invoice(UUID_A), invoice(UUID_B, "RE0061")]))
        self.assertEqual(self.poll(INVOICES, answer([invoice(UUID_A)], cursor="cDM="))[0], (0, 0))
        self.assertEqual(dashboard.kigis(self.user)["invoice_count"], 2)

    def test_tasks_listed_for_the_person(self):
        self.classify()
        _outcome, client = self.poll(TASKS, answer([task(due="2020-01-01")]))
        self.assertEqual(client.calls[0][1]["zugewiesen"], "ich")
        tile = dashboard.kigis(self.user)
        self.assertEqual(tile["task_count"], 1)
        self.assertEqual(tile["task_overdue"], 1)
        self.assertEqual(tile["tasks"][0]["due"], date(2020, 1, 1))


@override_settings(LANGUAGE_CODE="de")
class TileViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def test_unconfigured_tile_explains_the_setup(self):
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, 'id="kigis"')
        self.assertContains(response, "Noch nicht eingerichtet")

    def test_tile_comes_after_the_systems_card(self):
        html = self.client.get(reverse("web:home")).content.decode()
        self.assertLess(html.index("Systeme"), html.index('id="kigis"'))

    def test_tile_shows_invoices_and_tasks_and_refreshes(self):
        conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp"}
        )
        sync_tools(conn, [ToolSpec(INVOICES.tool), ToolSpec(TASKS.tool)], on_behalf_of=self.user)
        for tool in Tool.objects.filter(connection=conn):
            classify_tool(tool, "read", by_user=self.user)
        for watch, result in (
            (INVOICES, answer([invoice(due="2020-01-01", offener_betrag=1234.5)])),
            (TASKS, answer([task()])),
        ):
            with mock.patch("jeeves.connections.tools.client_for", return_value=FakeClient(result)):
                notices.poll_watch(watch, on_behalf_of=self.user)
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, f'hx-get="{reverse("web:live_kigis")}"')
        live = self.client.get(reverse("web:live_kigis"))
        self.assertNotContains(live, "<html")
        self.assertContains(live, "RE0065 · Kunde GmbH")
        self.assertContains(live, "1.234,50 €")
        self.assertContains(live, "überfällig")
        self.assertContains(live, 'href="https://kigis.example.com/aufgaben/T-0002/"')
        self.assertContains(live, "Dokumente nach Serverumzug prüfen")
        # Not under "Braucht dich".
        self.assertEqual(home.context["decisions"]["count"], 0)

    def test_other_users_board_is_not_shown(self):
        Notice.objects.create(
            source="kigis-invoices",
            key=UUID_A,
            title="RE0099 · Fremd",
            on_behalf_of=get_user_model().objects.create_user("other"),
            last_seen_at=timezone.now(),
        )
        self.assertNotContains(self.client.get(reverse("web:live_kigis")), "RE0099")


class KigisBoardIsReadOnlyContract(SimpleTestCase):
    """The KiGis tile reads only and never needs you (ADR 0046). Never removed."""

    def test_kigis_watches_are_board_watches_on_read_tools(self):
        for watch in (INVOICES, TASKS):
            self.assertFalse(watch.needs_you)
            self.assertEqual(watch.connection, "kigis")
        self.assertIn("Tool.Classification.READ", inspect.getsource(notices._callable_read_tool))

    def test_board_sources_are_excluded_from_needs_you(self):
        self.assertIn("BOARD_SOURCES", inspect.getsource(notices.open_notices))

    def test_tile_does_not_call_kigis(self):
        source = inspect.getsource(dashboard.kigis)
        self.assertNotIn("call_tool", source)
