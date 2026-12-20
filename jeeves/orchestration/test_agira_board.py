"""Agira tile (ADR 0053): open issues, queued/running jobs, recently closed; read only."""

import inspect
import json
from datetime import timedelta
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

ITEMS = next(w for w in notices.WATCHES if w.source == "agira-items")
CLOSED = next(w for w in notices.WATCHES if w.source == "agira-closed")
JOBS = next(w for w in notices.WATCHES if w.source == "agira-jobs")
BASE = "https://agira.example.com"


def item(item_id=101, status="Working", title="Agira-Kachel", **extra):
    return {
        "id": item_id,
        "title": title,
        "status": status,
        "status_name": {"Testing": "Implemented", "Review": "Clarification"}.get(status, status),
        "project": {"id": 25, "name": "Jeeves"},
        "type": {"key": "feature", "name": "Feature"},
        "parent_id": None,
        "updated_at": timezone.now().isoformat(),
        "closed_at": None,
        "url": f"{BASE}/items/{item_id}/",
        **extra,
    }


def job(job_id=7, column="running", status="running", **extra):
    now = timezone.now()
    return {
        "job_id": job_id,
        "kind": "issue",
        "status": status,
        "state": column,
        "column": column,
        "provider": "claude",
        "model": "sonnet",
        "long_running": False,
        "item": {
            "id": 101,
            "title": "Agira-Kachel",
            "status": "Working",
            "url": f"{BASE}/items/101/",
        },
        "project": {"id": 25, "name": "Jeeves"},
        "parent_job_id": None,
        "pr_number": None,
        "pr_url": None,
        "job_url": f"{BASE}/claude-queue/{job_id}/",
        "created_at": (now - timedelta(minutes=10)).isoformat(),
        "started_at": now.isoformat() if column == "running" else None,
        "limit_reset_at": None,
        **extra,
    }


def page(entries, truncated=False):
    payload = {"items": entries, "total": len(entries), "truncated": truncated}
    return ToolResult(is_error=False, texts=[json.dumps(payload)], structured=payload)


def jobs(entries):
    return ToolResult(is_error=False, texts=[], structured={"result": entries})


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ParserTests(SimpleTestCase):
    def test_open_item(self):
        data = notices.parse_agira_item(item())
        self.assertEqual(data.key, "101")
        self.assertEqual(data.title, "Agira-Kachel")
        self.assertEqual(data.reason, "Working")
        self.assertEqual(data.detail, "#101 · Jeeves · Feature")
        self.assertEqual(data.url, f"{BASE}/items/101/")
        self.assertEqual(data.data["status"], "Working")

    def test_open_and_closed_parsers_keep_to_their_side(self):
        self.assertIsNone(notices.parse_agira_item(item(status="Closed")))
        self.assertIsNone(notices.parse_agira_closed_item(item(status="Working")))
        closed = notices.parse_agira_closed_item(
            item(status="Closed", closed_at="2026-12-12T10:00:00+00:00")
        )
        self.assertEqual(closed.data["closed_at"], "2026-12-12T10:00:00+00:00")

    def test_unreadable_or_unsafe_entries(self):
        self.assertIsNone(notices.parse_agira_item(item(item_id="101")))
        self.assertIsNone(notices.parse_agira_item(item(status="Gone")))
        self.assertIsNone(notices.parse_agira_job(job(column="done")))
        self.assertIsNone(notices.parse_agira_job(job(job_id=True)))
        self.assertEqual(notices.parse_agira_item(item(url="javascript:alert(1)")).url, "")
        self.assertEqual(
            notices.parse_agira_item(item(updated_at="gestern")).data["updated_at"], ""
        )

    def test_job_with_links(self):
        data = notices.parse_agira_job(
            job(pr_number=12, pr_url="https://github.com/gdsanger/Jeeves/pull/12")
        )
        self.assertEqual(data.key, "7")
        self.assertEqual(data.title, "Agira-Kachel")
        self.assertEqual(data.detail, "#101 · Jeeves · claude sonnet")
        self.assertEqual(data.url, f"{BASE}/claude-queue/7/")
        self.assertEqual([link["label"] for link in data.links], ["PR #12", "Item #101"])
        self.assertEqual(data.data["column"], "running")

    def test_arguments_are_built_by_code(self):
        conn = Connection(slug="agira", kind="mcp")
        self.assertEqual(ITEMS.arguments(conn), {"state": "open", "limit": 200})
        self.assertEqual(CLOSED.arguments(conn), {"state": "closed", "days": 7, "limit": 200})
        self.assertEqual(JOBS.arguments(conn), {})


class BoardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="Agira", slug="agira", kind="mcp", config={"url": f"{BASE}/mcp"}
        )
        sync_tools(
            self.conn,
            [ToolSpec("list_items_overview"), ToolSpec("list_agent_queue_active")],
            on_behalf_of=self.user,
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
        outcome, client = self.poll(ITEMS, page([item()]))
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])
        self.assertFalse(dashboard.agira(self.user)["configured"])

    def test_ready_queue_watch_does_not_count_as_set_up(self):
        # Regression: only list_agent_queue_attention was classified, the tile claimed to be
        # set up and said "Kein offenes Issue" instead of naming the missing tools.
        sync_tools(
            self.conn,
            [
                ToolSpec("list_items_overview"),
                ToolSpec("list_agent_queue_active"),
                ToolSpec("list_agent_queue_attention"),
            ],
            on_behalf_of=self.user,
        )
        classify_tool(
            Tool.objects.get(connection=self.conn, name="list_agent_queue_attention"),
            "read",
            by_user=self.user,
        )
        tile = dashboard.agira(self.user)
        self.assertFalse(tile["configured"])
        self.assertEqual(tile["missing_tools"], ["list_agent_queue_active", "list_items_overview"])
        self.classify()
        tile = dashboard.agira(self.user)
        self.assertTrue(tile["configured"])
        self.assertEqual(tile["missing_tools"], [])

    def test_inbox_items_are_listed_after_the_moving_ones(self):
        self.classify()
        self.poll(ITEMS, page([item(1496, "Inbox", "ValueError in Findus"), item(5, "Working")]))
        tile = dashboard.agira(self.user)
        self.assertEqual([r["notice"].key for r in tile["items"]], ["5", "1496"])

    def test_board_notices_never_count_as_needs_you(self):
        self.classify()
        self.poll(ITEMS, page([item(status="Review")]))
        self.poll(CLOSED, page([item(202, status="Closed")]))
        self.poll(JOBS, jobs([job()]))
        self.assertEqual(Notice.objects.count(), 3)
        self.assertEqual(notices.open_notices(self.user).count(), 0)
        self.assertEqual(dashboard.core(self.user)["needs"], 0)

    def test_tile_orders_jobs_and_items(self):
        self.classify()
        old = (timezone.now() - timedelta(days=3)).isoformat()
        self.poll(
            ITEMS,
            page(
                [
                    item(1, "Backlog", "Irgendwann"),
                    item(2, "Testing", "Umgesetzt"),
                    item(3, "Review", "Frage offen", updated_at=old),
                    item(4, "Working", "Wird gebaut", updated_at=old),
                    item(5, "Working", "Frisch"),
                ]
            ),
        )
        self.poll(JOBS, jobs([job(8, "queued", "queued"), job(7)]))
        tile = dashboard.agira(self.user)
        self.assertTrue(tile["configured"])
        self.assertEqual([r["notice"].key for r in tile["jobs"]], ["7", "8"])
        self.assertEqual((tile["running_count"], tile["queued_count"]), (1, 1))
        self.assertEqual(
            [r["notice"].title for r in tile["items"]], ["Frisch", "Wird gebaut", "Frage offen"]
        )
        self.assertEqual(tile["item_count"], 5)
        self.assertEqual(tile["active_count"], 3)
        self.assertEqual(
            [(s["status"], s["count"]) for s in tile["status_counts"]],
            [("Working", 2), ("Review", 1), ("Testing", 1), ("Backlog", 1)],
        )

    def test_finished_job_and_closed_item_disappear(self):
        self.classify()
        self.poll(JOBS, jobs([job(7), job(8, "queued", "queued")]))
        self.assertEqual(self.poll(JOBS, jobs([job(8)]))[0], (0, 1))
        self.poll(ITEMS, page([item(1), item(2)]))
        self.assertEqual(self.poll(ITEMS, page([item(1)]))[0], (0, 1))
        self.assertEqual(dashboard.agira(self.user)["item_count"], 1)

    def test_truncated_page_resolves_nothing(self):
        self.classify()
        self.poll(ITEMS, page([item(1), item(2)]))
        self.assertEqual(self.poll(ITEMS, page([item(1)], truncated=True))[0], (0, 0))
        self.assertEqual(dashboard.agira(self.user)["item_count"], 2)

    def test_closed_newest_first_and_attention_counted(self):
        self.classify()
        self.poll(
            CLOSED,
            page(
                [
                    item(1, "Closed", "Älter", closed_at="2026-12-10T09:00:00+00:00"),
                    item(2, "Closed", "Neuer", closed_at="2026-12-12T09:00:00+00:00"),
                ]
            ),
        )
        Notice.objects.create(
            source="agira-queue",
            key="9:merge_missing",
            title="Merge fehlt",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        tile = dashboard.agira(self.user)
        self.assertEqual([r["notice"].title for r in tile["closed"]], ["Neuer", "Älter"])
        self.assertEqual(tile["closed_count"], 2)
        self.assertEqual(tile["attention"], 1)


@override_settings(LANGUAGE_CODE="de")
class TileViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)

    def test_unconfigured_tile_explains_the_setup(self):
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, 'id="agira"')
        self.assertContains(response, "list_agent_queue_active")

    def test_tile_sits_between_systems_and_kigis(self):
        html = self.client.get(reverse("web:home")).content.decode()
        self.assertLess(html.index("Systeme"), html.index('id="agira"'))
        self.assertLess(html.index('id="agira"'), html.index('id="kigis"'))

    def test_tile_shows_jobs_items_and_closed_and_refreshes(self):
        conn = Connection.objects.create(
            name="Agira", slug="agira", kind="mcp", config={"url": f"{BASE}/mcp"}
        )
        sync_tools(
            conn,
            [ToolSpec("list_items_overview"), ToolSpec("list_agent_queue_active")],
            on_behalf_of=self.user,
        )
        for tool in Tool.objects.filter(connection=conn):
            classify_tool(tool, "read", by_user=self.user)
        for watch, result in (
            (JOBS, jobs([job(9, "running", "waiting_limit")])),
            (ITEMS, page([item(5, "Review", "Frage offen")])),
            (
                CLOSED,
                page([item(6, "Closed", "Erledigtes Ding", closed_at=timezone.now().isoformat())]),
            ),
        ):
            with mock.patch("jeeves.connections.tools.client_for", return_value=FakeClient(result)):
                notices.poll_watch(watch, on_behalf_of=self.user)
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, f'hx-get="{reverse("web:live_agira")}"')
        self.assertEqual(home.context["decisions"]["count"], 0)
        live = self.client.get(reverse("web:live_agira"))
        self.assertNotContains(live, "<html")
        self.assertContains(live, f'href="{BASE}/claude-queue/9/"')
        self.assertContains(live, "wartet auf Kontingent")
        self.assertContains(live, "Frage offen")
        self.assertContains(live, "Klärung")
        self.assertContains(live, "Erledigtes Ding")
        self.assertContains(live, "Geschlossen, letzte 7 Tage")

    def test_other_users_board_is_not_shown(self):
        Notice.objects.create(
            source="agira-items",
            key="99",
            title="Fremdes Issue",
            data={"status": "Working"},
            on_behalf_of=get_user_model().objects.create_user("other"),
            last_seen_at=timezone.now(),
        )
        self.assertNotContains(self.client.get(reverse("web:live_agira")), "Fremdes Issue")


class AgiraBoardIsReadOnlyContract(SimpleTestCase):
    """The Agira tile reads only and never needs you (ADR 0053). Never removed."""

    def test_agira_board_watches_are_board_watches(self):
        for watch in (ITEMS, CLOSED, JOBS):
            self.assertFalse(watch.needs_you)
            self.assertEqual(watch.connection, "agira")
            self.assertIn(watch.source, notices.BOARD_SOURCES)

    def test_jobs_waiting_for_a_human_still_need_you(self):
        queue = next(w for w in notices.WATCHES if w.source == "agira-queue")
        self.assertTrue(queue.needs_you)

    def test_tile_does_not_call_agira(self):
        self.assertNotIn("call_tool", inspect.getsource(dashboard.agira))
