"""Open invoice totals per currency (ADR 0112): never added across currencies, never converted,
a missing currency flagged, the same groups on the tile, in the briefing and in its mail."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.orchestration import briefing, dashboard, notices
from jeeves.orchestration.models import Notice

from . import test_kigis_board as board
from .test_kigis_board import INVOICES, UUID_A, UUID_B, answer, invoice

UUID_C = "3b6f8d0e-2a4c-4e57-9f1b-6d2c8a7e5b10"


class CurrencyCodeTests(SimpleTestCase):
    def test_codes_are_normalized_and_never_defaulted(self):
        self.assertEqual(notices.currency_code(" usd "), "USD")
        self.assertEqual(notices.currency_code("EUR"), "EUR")
        for value in (None, "", "EURO", "€", "E1R", 978):
            self.assertEqual(notices.currency_code(value), "", value)

    def test_parser_keeps_a_missing_currency_missing(self):
        data = notices.parse_kigis_invoice(invoice(waehrung=None), None)
        self.assertEqual(data.data["currency"], "")
        self.assertEqual(
            notices.parse_kigis_invoice(invoice(waehrung="chf"), None).data["currency"], "CHF"
        )

    def test_draft_without_currency_says_so(self):
        entry = invoice(status="entwurf", nummer=None, belegdatum="2026-12-01", waehrung=None)
        data = notices.parse_kigis_draft(entry, None)
        self.assertIn("727,40 Währung fehlt", data.detail)
        self.assertEqual(data.data["currency"], "")


@override_settings(LANGUAGE_CODE="de")
class CurrencyTotalsTests(TestCase):
    setUp_board = board.BoardTests.setUp
    classify = board.BoardTests.classify
    poll = board.BoardTests.poll

    def setUp(self):
        self.setUp_board()
        self.classify()
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def fixture(self, *extra):
        """EUR 1,000 overdue and USD 500 due tomorrow (the acceptance case)."""
        entries = [
            invoice(
                UUID_A,
                "RE0070",
                due=(self.today - timedelta(days=3)).isoformat(),
                offener_betrag=1000,
                summe_brutto=1000,
            ),
            invoice(
                UUID_B,
                "RE0071",
                due=(self.today + timedelta(days=1)).isoformat(),
                offener_betrag=500,
                summe_brutto=500,
                waehrung="usd",
            ),
            *extra,
        ]
        self.poll(INVOICES, answer(entries))

    def briefing_html(self, content):
        return render_to_string(
            "web/_briefing_body.html", {"briefing": SimpleNamespace(content=content)}
        )

    def test_tile_groups_open_and_overdue_per_currency(self):
        self.fixture()
        tile = dashboard.kigis(self.user)
        self.assertEqual(
            [(t["currency"], t["count"], t["sum"]) for t in tile["invoice_totals"]],
            [("EUR", 1, Decimal("1000.00")), ("USD", 1, Decimal("500.00"))],
        )
        self.assertEqual(
            [
                (t["currency"], t["overdue_count"], t["overdue_sum"])
                for t in tile["invoice_overdue_totals"]
            ],
            [("EUR", 1, Decimal("1000.00"))],
        )
        self.assertEqual((tile["invoice_count"], tile["invoice_overdue"]), (2, 1))
        self.assertEqual(tile["invoice_currency_missing"], 0)

    def test_partial_payments_count_with_their_open_amount(self):
        self.fixture(
            invoice(
                UUID_C,
                "RE0072",
                zahlstatus="teilbezahlt",
                summe_brutto=800,
                offener_betrag=300.55,
            )
        )
        eur = dashboard.kigis(self.user)["invoice_totals"][0]
        self.assertEqual((eur["count"], eur["sum"]), (2, Decimal("1300.55")))

    def test_missing_currency_is_its_own_flagged_group(self):
        self.fixture(invoice(UUID_C, "RE0073", waehrung=None, offener_betrag=42))
        tile = dashboard.kigis(self.user)
        self.assertEqual([t["currency"] for t in tile["invoice_totals"]], ["EUR", "USD", ""])
        self.assertEqual(tile["invoice_totals"][-1]["sum"], Decimal("42.00"))
        self.assertEqual(tile["invoice_currency_missing"], 1)
        html = self.client.get(reverse("web:live_kigis")).content.decode()
        self.assertIn("Währung fehlt", html)
        self.assertIn("1 Rechnung ohne Währung", html)
        content = briefing.compose(self.user)
        self.assertEqual(content["kigis"]["currency_missing"], 1)
        self.assertIn("42,00 (Währung fehlt)", briefing.text(content))
        self.assertIn("1 ohne Währung", briefing.text(content))
        self.assertIn("Währung fehlt", self.briefing_html(content))

    def test_a_stored_lowercase_code_joins_its_group(self):
        self.fixture()
        Notice.objects.filter(key=UUID_B).update(data={"open_amount": "500.00", "currency": "usd"})
        codes = [t["currency"] for t in dashboard.kigis(self.user)["invoice_totals"]]
        self.assertEqual(codes, ["EUR", "USD"])

    def test_tile_shows_both_open_totals_and_only_eur_overdue(self):
        self.fixture()
        html = self.client.get(reverse("web:live_kigis")).content.decode()
        sums = html[html.index("kigis-sums") : html.index("Offene Rechnungen")]
        opened, overdue = sums.split('<div class="overdue">')
        self.assertIn("1.000,00 €", opened)
        self.assertIn("500,00 USD", opened)
        self.assertIn("1.000,00 €", overdue)
        self.assertNotIn("USD", overdue)
        self.assertNotIn("Währung fehlt", html)

    def test_briefing_text_and_page_use_the_same_groups(self):
        self.fixture()
        content = briefing.compose(self.user)
        kigis = content["kigis"]
        self.assertEqual(
            kigis["totals"],
            [
                {"currency": "EUR", "label": "€", "count": 1, "sum": "1.000,00"},
                {"currency": "USD", "label": "USD", "count": 1, "sum": "500,00"},
            ],
        )
        self.assertEqual(
            kigis["overdue_totals"],
            [{"currency": "EUR", "label": "€", "count": 1, "sum": "1.000,00"}],
        )
        self.assertNotIn("invoice_sum", kigis)
        text = briefing.text(content)
        self.assertIn(
            "KiGis: 2 offene Rechnungen, 1.000,00 € + 500,00 USD, davon 1 überfällig (1.000,00 €)",
            text,
        )
        html = self.briefing_html(content)
        self.assertIn("2 offene Rechnungen, 1.000,00 € + 500,00 USD", html)
        overdue = html[html.index("1 überfällig") :]
        self.assertIn("1.000,00 €", overdue)
        self.assertNotIn("USD", overdue)

    def test_an_empty_list_renders(self):
        self.poll(INVOICES, answer([]))
        tile = dashboard.kigis(self.user)
        self.assertEqual((tile["invoice_totals"], tile["invoice_overdue_totals"]), ([], []))
        html = self.client.get(reverse("web:live_kigis")).content.decode()
        self.assertIn("Keine Rechnung wartet auf Zahlung.", html)
        content = briefing.compose(self.user)
        self.assertEqual(content["kigis"]["totals"], [])
        self.assertNotIn("KiGis:", briefing.text(content))
        self.assertNotIn(">KiGis<", self.briefing_html(content))

    def test_a_briefing_stored_before_the_groups_still_reads(self):
        content = briefing.compose(self.user)
        content["kigis"] = {
            "invoices": 2,
            "invoices_overdue": 1,
            "invoice_sum": "1.651,98",
            "invoice_overdue_sum": "924,58",
            "tasks": 0,
            "tasks_overdue": 0,
        }
        self.assertIn(
            "KiGis: 2 offene Rechnungen, 1.651,98 €, davon 1 überfällig (924,58 €)",
            briefing.text(content),
        )
        html = self.briefing_html(content)
        self.assertIn("2 offene Rechnungen, 1.651,98 €", html)
        self.assertIn("1 überfällig, 924,58 €", html)
