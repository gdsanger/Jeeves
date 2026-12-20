"""Calendar appointments on the dashboard (ADR 0049): read only, through the tool gate."""

import json
from datetime import UTC, datetime, time, timedelta
from unittest import mock

import httpx
from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.connections import m365
from jeeves.connections.catalogue import classify_tool
from jeeves.connections.m365_tools import TARGET_ARGS, TOOLS, M365Tools, calendar_addresses
from jeeves.connections.models import Connection, Mailbox, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.orchestration import calendar, dashboard
from jeeves.orchestration.models import CalendarEvent, Todo
from jeeves.orchestration.schedules import SYSTEM


def local(day, hour=0, minute=0):
    return timezone.make_aware(
        datetime.combine(day, time(hour, minute)), timezone.get_current_timezone()
    )


def graph_event(graph_id="e1", subject="Abstimmung", start=None, end=None, **extra):
    start = start or datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
    end = end or start + timedelta(hours=1)
    return {
        "id": graph_id,
        "subject": subject,
        "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
        "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": "UTC"},
        "isAllDay": False,
        "isCancelled": False,
        "location": {"displayName": "Büro"},
        "showAs": "busy",
        "sensitivity": "normal",
        "webLink": "https://outlook.office365.com/owa/?itemid=x",
        "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/x"},
        **extra,
    }


def tool_event(key="e1", start=None, end=None, **extra):
    start = start or timezone.now() + timedelta(hours=1)
    end = end or start + timedelta(hours=1)
    return {
        "id": key,
        "subject": "Abstimmung",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "all_day": False,
        "location": "Büro",
        "show_as": "busy",
        "private": False,
        "web_link": "https://outlook.office365.com/owa/?itemid=x",
        "join_url": "",
        **extra,
    }


class ParserTests(SimpleTestCase):
    def test_graph_entry_is_read_in_utc(self):
        entry = m365._event(graph_event(sensitivity="private"))
        self.assertEqual(entry.start, datetime(2026, 12, 13, 9, 0, tzinfo=UTC))
        self.assertEqual(entry.location, "Büro")
        self.assertTrue(entry.private)
        self.assertTrue(entry.join_url.startswith("https://teams.microsoft.com/"))

    def test_cancelled_and_foreign_time_zones_are_skipped(self):
        self.assertIsNone(m365._event(graph_event(isCancelled=True)))
        other = graph_event()
        other["start"]["timeZone"] = "W. Europe Standard Time"
        self.assertIsNone(m365._event(other))

    def test_all_day_stays_on_its_local_date(self):
        data = calendar.parse_m365_event(
            tool_event(
                start=datetime(2026, 12, 13, tzinfo=UTC),
                end=datetime(2026, 12, 14, tzinfo=UTC),
                all_day=True,
            )
        )
        self.assertEqual(timezone.localtime(data.starts_at).date().isoformat(), "2026-12-13")
        self.assertEqual(timezone.localtime(data.starts_at).hour, 0)
        self.assertEqual(timezone.localtime(data.ends_at).date().isoformat(), "2026-12-14")

    def test_unsafe_links_and_unreadable_entries_are_dropped(self):
        data = calendar.parse_m365_event(
            tool_event(web_link="javascript:alert(1)", join_url="http://x.example/")
        )
        self.assertEqual((data.url, data.join_url), ("", ""))
        self.assertIsNone(calendar.parse_m365_event(tool_event(key="")))
        self.assertIsNone(calendar.parse_m365_event(tool_event(start=None) | {"start": "x"}))
        now = timezone.now()
        self.assertIsNone(
            calendar.parse_m365_event(tool_event(start=now, end=now - timedelta(hours=1)))
        )

    def test_calendar_tool_is_read_only_and_has_no_target(self):
        spec = next(t for t in TOOLS if t.name == "list_calendar_events")
        self.assertTrue(spec.annotations["readOnlyHint"])
        self.assertEqual(TARGET_ARGS["list_calendar_events"], [])

    def test_no_calendar_write_on_the_allow_list(self):
        # Jeeves never writes to a calendar (ADR 0049).
        for method, pattern, _check in m365.WRITE_ALLOW_LIST:
            for path in ("/users/a@b.de/events", "/users/a@b.de/calendar/events/x"):
                self.assertFalse(pattern.match(path), (method, path))

    def test_budget_and_one_read_fit_the_cluster_timeout(self):
        # Token request plus every page, each within the HTTP timeout, started at the end of the
        # budget, must still end before django-q stops the job (CLAUDE.md nesting rule).
        one_read = settings.JEEVES_CALENDAR_HTTP_TIMEOUT * (1 + m365.EVENT_PAGES_MAX)
        self.assertLess(
            settings.JEEVES_CALENDAR_BUDGET_SECONDS + one_read, settings.Q_CLUSTER["timeout"]
        )

    def test_schedule_exists(self):
        self.assertEqual(
            SYSTEM["jeeves:calendar"]["func"], "jeeves.orchestration.jobs.sync_calendars"
        )


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class GraphToolTests(TestCase):
    def setUp(self):
        self.conn = Connection.objects.create(
            name="M365 GDS",
            slug="m365gds",
            kind="m365",
            config={"tenant_id": "t", "client_id": "c"},
        )
        self.conn.set_secret("s")
        self.conn.save()
        Mailbox.objects.create(connection=self.conn, address="CA@gds.example")
        self.requests = []

    def graph(self, pages):
        pages = list(pages)

        def stub(request):
            if "oauth2" in str(request.url):
                return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
            self.requests.append(request)
            return httpx.Response(200, json=pages.pop(0))

        return m365.GraphClient(self.conn, http=httpx.Client(transport=httpx.MockTransport(stub)))

    def call(self, graph, **arguments):
        args = {"calendar": "ca@gds.example", "start": "2026-12-13", "days": 2, **arguments}
        return M365Tools(self.conn, graph=graph).call_tool("list_calendar_events", args)

    def test_reads_calendar_view_of_a_mailbox(self):
        graph = self.graph([{"value": [graph_event(), graph_event("e2", isCancelled=True)]}])
        result = self.call(graph)
        self.assertFalse(result.is_error)
        self.assertEqual([e["id"] for e in result.structured["events"]], ["e1"])
        [request] = self.requests
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/v1.0/users/ca@gds.example/calendarView")
        self.assertEqual(request.url.params["startDateTime"], "2026-12-12T23:00:00Z")
        self.assertEqual(request.url.params["endDateTime"], "2026-12-14T23:00:00Z")
        self.assertNotIn("body", request.url.params["$select"])
        self.assertNotIn("attendees", request.url.params["$select"])

    def test_pages_are_bounded(self):
        more = {"value": [graph_event()], "@odata.nextLink": m365.GRAPH_BASE + "/next"}
        graph = self.graph([more] * (m365.EVENT_PAGES_MAX + 2))
        self.assertTrue(self.call(graph).structured["truncated"])
        self.assertEqual(len(self.requests), m365.EVENT_PAGES_MAX)

    def test_only_the_connections_calendars_are_read(self):
        graph = self.graph([])
        self.assertTrue(self.call(graph, calendar="chef@gds.example").is_error)
        self.assertTrue(self.call(graph, days=15).is_error)
        self.assertTrue(self.call(graph, days=True).is_error)
        self.assertTrue(self.call(graph, start="morgen").is_error)
        self.assertEqual(self.requests, [])

    def test_configured_calendars_replace_the_mailboxes(self):
        self.assertEqual(calendar_addresses(self.conn), ["ca@gds.example"])
        self.conn.config["calendars"] = ["Team@gds.example"]
        self.assertEqual(calendar_addresses(self.conn), ["team@gds.example"])
        self.conn.config["calendars"] = []
        self.assertEqual(calendar_addresses(self.conn), [])

    def test_graph_error_is_a_tool_error(self):
        def stub(request):
            if "oauth2" in str(request.url):
                return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
            return httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}})

        graph = m365.GraphClient(self.conn, http=httpx.Client(transport=httpx.MockTransport(stub)))
        result = self.call(graph)
        self.assertTrue(result.is_error)


class FakeTools:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call_tool(self, name, arguments):
        from jeeves.connections.mcp_client import ToolResult

        self.calls.append((name, arguments))
        answer = self.answers.get(arguments["calendar"])
        if answer is None:
            return ToolResult(is_error=True, texts=["Graph error 403."])
        data = {"calendar": arguments["calendar"], "events": answer}
        return ToolResult(is_error=False, texts=[json.dumps(data)], structured=data)


class SyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(name="M365 GDS", slug="m365gds", kind="m365")
        Mailbox.objects.create(connection=self.conn, address="ca@gds.example")
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        self.tool = Tool.objects.get(connection=self.conn, name="list_calendar_events")

    def classify(self, value="read"):
        classify_tool(self.tool, value, by_user=self.user)

    def sync(self, answers):
        fake = FakeTools(answers)
        with mock.patch("jeeves.connections.tools.client_for", return_value=fake):
            stats = calendar.sync_calendars()
        return stats, fake

    def test_unclassified_or_write_classified_tool_is_never_called(self):
        stats, fake = self.sync({"ca@gds.example": [tool_event()]})
        self.assertEqual(fake.calls, [])
        self.classify("write")
        stats, fake = self.sync({"ca@gds.example": [tool_event()]})
        self.assertEqual(fake.calls, [])
        self.assertFalse(CalendarEvent.objects.exists())
        self.assertFalse(dashboard.agenda(self.user)["calendars"])

    def test_read_stores_and_replaces_the_snapshot(self):
        self.classify()
        stats, fake = self.sync({"ca@gds.example": [tool_event("e1"), tool_event("e2")]})
        self.assertEqual(stats["added"], 2)
        self.assertEqual(
            fake.calls[0][1],
            {"calendar": "ca@gds.example", "start": timezone.localdate().isoformat(), "days": 2},
        )
        event = CalendarEvent.objects.get(external_id="e1")
        self.assertEqual((event.source, event.on_behalf_of), ("m365:m365gds", self.user))
        stats, _ = self.sync({"ca@gds.example": [tool_event("e2", subject="Neu")]})
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(CalendarEvent.objects.get().title, "Neu")

    def test_failed_read_keeps_the_snapshot(self):
        self.classify()
        self.sync({"ca@gds.example": [tool_event()]})
        stats, _ = self.sync({})
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(CalendarEvent.objects.count(), 1)

    def test_unreadable_answer_is_not_an_empty_calendar(self):
        self.classify()
        self.sync({"ca@gds.example": [tool_event()]})
        stats, _ = self.sync({"ca@gds.example": [{"id": 1}]})
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(CalendarEvent.objects.count(), 1)

    def test_switched_off_source_loses_its_appointments(self):
        self.classify()
        self.sync({"ca@gds.example": [tool_event()]})
        self.conn.enabled = False
        self.conn.save()
        self.sync({})
        self.assertFalse(CalendarEvent.objects.exists())

    def test_past_appointments_are_removed(self):
        self.classify()
        yesterday = timezone.localdate() - timedelta(days=1)
        CalendarEvent.objects.create(
            source="m365:m365gds",
            calendar="ca@gds.example",
            external_id="old",
            starts_at=local(yesterday, 9),
            ends_at=local(yesterday, 10),
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        self.sync({})  # the read fails, the past appointment goes anyway
        self.assertFalse(CalendarEvent.objects.filter(external_id="old").exists())

    @override_settings(JEEVES_CALENDAR_BUDGET_SECONDS=-1)
    def test_spent_budget_starts_no_read(self):
        self.classify()
        stats, fake = self.sync({"ca@gds.example": [tool_event()]})
        self.assertEqual((stats["skipped"], fake.calls), (1, []))


class AgendaTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        Connection.objects.create(name="M365 GDS", slug="m365gds", kind="m365")
        self.today = timezone.localdate()
        self.tomorrow = self.today + timedelta(days=1)

    def event(self, key, start, end, **extra):
        return CalendarEvent.objects.create(
            source="m365:m365gds",
            calendar="ca@gds.example",
            external_id=key,
            title=key,
            starts_at=start,
            ends_at=end,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
            **extra,
        )

    def todo(self, title, due, status=Todo.Status.OPEN):
        return Todo.objects.create(
            text=title, title=title, due_on=due, status=status, on_behalf_of=self.user
        )

    def test_days_hold_appointments_todos_and_proposals(self):
        self.event("Termin", local(self.today, 10), local(self.today, 11))
        self.event(
            "Urlaub", local(self.tomorrow), local(self.tomorrow + timedelta(days=1)), all_day=True
        )
        self.event("Nachtschicht", local(self.today, 22), local(self.tomorrow, 2))
        self.todo("Alt", self.today - timedelta(days=3))
        self.todo("Morgen", self.tomorrow)
        self.todo("Später", self.today + timedelta(days=5))
        self.todo("Fertig", self.today, status=Todo.Status.DONE)
        Proposal.objects.create(
            skill="s",
            run_urn="jeeves:run:1",
            category="C",
            status=Proposal.Status.PENDING,
            title="Antwort",
            fingerprint="f",
            on_behalf_of=self.user,
            expires_at=local(self.today, 23, 30),
        )
        today, tomorrow = dashboard.agenda(self.user)["days"]
        self.assertEqual([r["event"].title for r in today["events"]], ["Termin", "Nachtschicht"])
        self.assertEqual([r["mode"] for r in today["events"]], ["range", "from"])
        self.assertEqual([r["todo"].title for r in today["todos"]], ["Alt"])
        self.assertTrue(today["todos"][0]["overdue"])
        self.assertEqual([r["proposal"].title for r in today["proposals"]], ["Antwort"])
        self.assertEqual([r["event"].title for r in tomorrow["events"]], ["Urlaub", "Nachtschicht"])
        self.assertEqual([r["mode"] for r in tomorrow["events"]], ["all_day", "until"])
        self.assertEqual(tomorrow["events"][0]["source"], "M365 GDS")
        self.assertEqual([r["todo"].title for r in tomorrow["todos"]], ["Morgen"])

    def test_all_day_appointment_ends_at_its_last_midnight(self):
        self.event("Feiertag", local(self.today), local(self.tomorrow), all_day=True)
        today, tomorrow = dashboard.agenda(self.user)["days"]
        self.assertEqual(len(today["events"]), 1)
        self.assertTrue(tomorrow["empty"])

    def test_dashboard_and_live_part_show_the_card(self):
        self.event("Kundentermin", local(self.today, 10), local(self.today, 11), private=True)
        self.client.force_login(self.user)
        for url in ("/", "/teile/agenda/"):
            response = self.client.get(url)
            self.assertContains(response, "Heute & morgen")
            self.assertContains(response, "Kundentermin")
            self.assertContains(response, "privat")

    def test_live_part_needs_login(self):
        self.assertEqual(self.client.get("/teile/agenda/").status_code, 302)
