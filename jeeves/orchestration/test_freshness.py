"""Freshness per source (ADR 0113): KiGis invoices vs tasks, partial answers, calendars.

Time is controlled: ``at(n)`` is n minutes after ``T0`` (the polling interval is 5 minutes, so
a source is stale after 10).
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import briefing, calendar, dashboard, freshness
from jeeves.orchestration import test_kigis_board as board
from jeeves.orchestration.models import CalendarEvent, Notice, SourceSync
from jeeves.orchestration.schedules import SYSTEM
from jeeves.orchestration.test_calendar import FakeTools, tool_event

T0 = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
INVOICES, TASKS = board.INVOICES, board.TASKS
UUID_A, UUID_B = board.UUID_A, board.UUID_B
FAILED = ToolResult(is_error=True, texts=["secret remote message"])


def at(minutes):
    """The clock stands ``minutes`` after T0."""
    return mock.patch("django.utils.timezone.now", return_value=T0 + timedelta(minutes=minutes))


def by_key(rows):
    return {row["key"]: row for row in rows}


class SmallTests(SimpleTestCase):
    def test_error_codes_are_short_words_never_a_message(self):
        self.assertEqual(freshness.safe_code("Boom: secret token!"), "error")
        self.assertEqual(freshness.safe_code(""), "error")
        self.assertLessEqual(len(freshness.safe_code("x" * 200)), 40)

    def test_schedules_use_the_intervals_freshness_judges_by(self):
        self.assertEqual(
            SYSTEM["jeeves:notices"]["minutes"], settings.JEEVES_NOTICES_INTERVAL_MINUTES
        )
        self.assertEqual(
            SYSTEM["jeeves:calendar"]["minutes"], settings.JEEVES_CALENDAR_INTERVAL_MINUTES
        )


class WatchFreshnessTests(TestCase):
    setUp_board = board.BoardTests.setUp
    classify = board.BoardTests.classify
    poll = board.BoardTests.poll

    def setUp(self):
        self.setUp_board()
        self.classify()
        self.client.force_login(self.user)

    def rows(self):
        return by_key(dashboard.kigis(self.user)["freshness"])

    def test_failed_invoices_do_not_age_the_tasks(self):
        with at(0):
            self.poll(INVOICES, board.answer([board.invoice()]))
            self.poll(TASKS, board.answer([board.task()]))
        with at(6):
            self.poll(INVOICES, FAILED)
            self.poll(TASKS, board.answer([board.task()]))
            invoices = self.rows()["kigis-invoices"]
            # One missed poll is not yet two missed intervals, but the failure is visible.
            self.assertEqual((invoices["state"], invoices["warn"]), ("fresh", False))
            self.assertEqual(invoices["error"], "tool_error")
            self.assertIn("tool_error", invoices["message"])
        with at(12):
            self.poll(INVOICES, FAILED)
            self.poll(TASKS, board.answer([board.task()]))
            rows = self.rows()
            invoices, tasks = rows["kigis-invoices"], rows["kigis-tasks"]
            self.assertEqual((invoices["state"], invoices["warn"]), ("stale", True))
            self.assertTrue(invoices["persistent"])
            self.assertEqual(invoices["last_success_at"], T0)
            self.assertEqual(invoices["last_attempt_at"], T0 + timedelta(minutes=12))
            self.assertEqual((tasks["state"], tasks["warn"], tasks["path"]), ("fresh", False, ""))
            # The last snapshot stays; the remote message is never stored or shown.
            self.assertEqual(Notice.objects.filter(source="kigis-invoices").count(), 1)
            self.assertNotIn("secret", invoices["message"])
            html = self.client.get(reverse("web:live_kigis")).content.decode()
            self.assertIn("KiGis Rechnungen", html)
            self.assertIn("veraltet", html)
            self.assertIn(reverse("web:control_room") + "#gesundheit", html)
            self.assertNotIn("secret", html)

    def test_a_stopped_worker_is_noticed_without_any_poll(self):
        with at(0):
            self.poll(INVOICES, board.answer([board.invoice()]))
        with at(9):
            self.assertEqual(self.rows()["kigis-invoices"]["state"], "fresh")
        with at(10):  # nothing ran meanwhile
            row = self.rows()["kigis-invoices"]
            self.assertEqual((row["state"], row["persistent"]), ("stale", True))

    def test_partial_answer_is_marked_and_resolves_nothing(self):
        with at(0):
            self.poll(INVOICES, board.answer([board.invoice(UUID_A), board.invoice(UUID_B, "RE2")]))
        with at(5):
            self.poll(INVOICES, board.answer([board.invoice(UUID_A)], cursor="next"))
            row = self.rows()["kigis-invoices"]
            self.assertEqual((row["state"], row["warn"]), ("partial", True))
            self.assertIn("unvollständig", row["message"])
            self.assertEqual(Notice.objects.filter(resolved_at__isnull=True).count(), 2)
            stored = SourceSync.objects.get(key="kigis-invoices")
            self.assertEqual((stored.complete, stored.error_code), (False, "partial"))
            self.assertEqual(stored.last_success_at, T0)  # a partial read is no success
            self.assertEqual(stored.last_result_count, 1)
        with at(10):
            self.poll(INVOICES, board.answer([board.invoice(UUID_A)]))
            self.assertEqual(self.rows()["kigis-invoices"]["state"], "fresh")
            self.assertEqual(Notice.objects.filter(resolved_at__isnull=True).count(), 1)

    def test_successful_empty_answer_is_recorded_and_not_never(self):
        self.assertEqual(self.rows()["kigis-invoices"]["state"], "never")
        self.assertEqual(self.rows()["kigis-invoices"]["message"], "noch nie gelesen")
        with at(0):
            self.poll(INVOICES, board.answer([]))
            row = self.rows()["kigis-invoices"]
            self.assertEqual((row["state"], row["empty"], row["count"]), ("fresh", True, 0))
            self.assertTrue(row["message"].startswith("leer"))
        self.assertEqual(self.rows()["kigis-tasks"]["state"], "never")

    def test_unreadable_response_is_not_an_empty_list(self):
        with at(0):
            self.poll(INVOICES, board.answer([board.invoice()]))
        with at(5):
            self.poll(INVOICES, ToolResult(is_error=False, texts=["invalid response"]))
            row = self.rows()["kigis-invoices"]
            self.assertEqual((row["error"], row["last_success_at"]), ("unreadable", T0))
            self.assertEqual(Notice.objects.filter(resolved_at__isnull=True).count(), 1)

    def test_a_first_failure_is_failed_not_never(self):
        with at(0):
            self.poll(TASKS, FAILED)
            row = self.rows()["kigis-tasks"]
            self.assertEqual((row["state"], row["error"]), ("failed", "tool_error"))
            self.assertFalse(row["persistent"])
        for minute in (5, 10):
            with at(minute):
                self.poll(TASKS, FAILED)
        with at(10):
            self.assertTrue(self.rows()["kigis-tasks"]["persistent"])

    def test_the_briefing_shows_each_source_and_old_ones_still_read(self):
        with at(0):
            self.poll(INVOICES, board.answer([board.invoice()]))
            self.poll(TASKS, board.answer([board.task()]))
        with at(12):
            self.poll(INVOICES, FAILED)
            self.poll(TASKS, board.answer([board.task()]))
            content = briefing.compose(self.user)
            rows = by_key(
                [{"key": r["label"], **r} for r in content["freshness"]],
            )
            self.assertEqual(rows["KiGis Rechnungen"]["state"], "stale")
            self.assertEqual(rows["KiGis Aufgaben"]["state"], "fresh")
            link = settings.JEEVES_BASE_URL + reverse("web:control_room") + "#gesundheit"
            text = briefing.text(content)
            self.assertIn("Stand der Daten", text)
            self.assertIn("KiGis Rechnungen: veraltet", text)
            self.assertIn(link, text)
            self.assertIn("KiGis Aufgaben: 1 Eintrag", text)
            html = render_to_string(
                "web/_briefing_body.html", {"briefing": SimpleNamespace(content=content)}
            )
            self.assertIn("KiGis Rechnungen", html)
            self.assertIn("im Leitstand ansehen", html)
            # A briefing stored before this decision has no list and renders as before.
            content.pop("freshness")
            self.assertNotIn("Stand der Daten", briefing.text(content))
            old = render_to_string(
                "web/_briefing_body.html", {"briefing": SimpleNamespace(content=content)}
            )
            self.assertNotIn("Stand der Daten", old)


class CalendarFreshnessTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(name="M365 GDS", slug="m365gds", kind="m365")
        Mailbox.objects.create(connection=self.conn, address="ca@gds.example")
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        tool = Tool.objects.get(connection=self.conn, name="list_calendar_events")
        classify_tool(tool, "read", by_user=self.user)

    def sync(self, answers, tools=FakeTools):
        with mock.patch("jeeves.connections.tools.client_for", return_value=tools(answers)):
            return calendar.sync_calendars()

    def row(self):
        rows = dashboard.agenda(self.user)["freshness"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_an_empty_calendar_is_not_a_calendar_never_read(self):
        with at(0):
            never = self.row()
            self.assertEqual((never["state"], never["empty"]), ("never", False))
            self.assertEqual(never["message"], "noch nie gelesen")
            self.sync({"ca@gds.example": []})
            empty = self.row()
        self.assertEqual((empty["state"], empty["empty"], empty["count"]), ("fresh", True, 0))
        self.assertTrue(empty["message"].startswith("leer"))
        self.assertIn("ca@gds.example", empty["label"])

    def test_a_failed_read_keeps_the_snapshot_and_ages_the_calendar(self):
        with at(0):
            self.sync({"ca@gds.example": [tool_event()]})
        with at(11):
            stats = self.sync({})
            row = self.row()
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(CalendarEvent.objects.count(), 1)
        self.assertEqual(
            (row["state"], row["error"], row["persistent"]), ("stale", "tool_error", True)
        )

    def test_a_truncated_answer_is_partial_and_removes_nothing(self):
        class Truncated(FakeTools):
            def call_tool(self, name, arguments):
                result = super().call_tool(name, arguments)
                result.structured["truncated"] = True
                return result

        with at(0):
            self.sync({"ca@gds.example": [tool_event("e1"), tool_event("e2")]})
        with at(5):
            stats = self.sync({"ca@gds.example": [tool_event("e2")]}, tools=Truncated)
            row = self.row()
        self.assertEqual((stats["partial"], stats["removed"]), (1, 0))
        self.assertEqual(CalendarEvent.objects.count(), 2)
        self.assertEqual((row["state"], row["warn"]), ("partial", True))
        with at(10):
            self.sync({"ca@gds.example": [tool_event("e2")]})
        self.assertEqual(CalendarEvent.objects.count(), 1)

    def test_each_calendar_is_judged_on_its_own(self):
        Mailbox.objects.create(connection=self.conn, address="other@gds.example")
        with at(0):
            self.sync({"ca@gds.example": [tool_event()]})
            rows = by_key(dashboard.agenda(self.user)["freshness"])
        self.assertEqual(rows["m365:m365gds|ca@gds.example"]["state"], "fresh")
        self.assertEqual(rows["m365:m365gds|other@gds.example"]["state"], "failed")
