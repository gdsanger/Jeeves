import inspect
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool, ToolInvocation
from jeeves.orchestration import dashboard, notices
from jeeves.orchestration.models import Notice
from jeeves.orchestration.schedules import wanted

WATCH = notices.WATCHES[0]


def case(job_id=769, state="merge_missing", **extra):
    return {
        "job_id": job_id,
        "kind": "issue",
        "state": state,
        "column": "merge_missing",
        "column_label": "Merge fehlt",
        "reason": "Merge fehlt",
        "item": {
            "id": 1491,
            "title": "Abhol- und Quittungs-API",
            "url": "https://agira.example.com/items/1491/",
        },
        "project": {"id": 3, "name": "TradingControlCenter"},
        "pr_number": 43,
        "pr_url": "https://github.com/o/r/pull/43",
        "job_url": f"https://agira.example.com/claude-queue/{job_id}/",
        **extra,
    }


class FakeClient:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return self.result


def structured(cases):
    return ToolResult(is_error=False, texts=[], structured={"result": cases})


class ParserTests(TestCase):
    def test_agira_case_becomes_notice_with_links(self):
        data = notices.parse_agira_queue_case(case())
        self.assertEqual(data.key, "769:merge_missing")
        self.assertEqual(data.title, "Abhol- und Quittungs-API")
        self.assertEqual(data.reason, "Merge fehlt")
        self.assertEqual(data.detail, "Item #1491 · TradingControlCenter · Merge fehlt")
        self.assertEqual(data.url, "https://agira.example.com/claude-queue/769/")
        self.assertEqual(
            data.links,
            [
                {"label": "PR #43", "url": "https://github.com/o/r/pull/43"},
                {"label": "Item #1491", "url": "https://agira.example.com/items/1491/"},
            ],
        )

    def test_unreadable_case_is_skipped(self):
        self.assertIsNone(notices.parse_agira_queue_case({"job_id": "x", "state": "a"}))
        self.assertIsNone(notices.parse_agira_queue_case({"job_id": 1}))

    def test_only_http_links_survive(self):
        data = notices.parse_agira_queue_case(
            case(job_url="javascript:alert(1)", pr_url="ftp://x/y")
        )
        self.assertEqual(data.url, "")
        self.assertEqual([link["label"] for link in data.links], ["Item #1491"])

    def test_entries_reads_structured_and_text_results(self):
        self.assertEqual(notices.entries(structured([case()])), [case()])
        text = ToolResult(
            is_error=False, texts=[json.dumps(case(1)), json.dumps([case(2)]), "nope"]
        )
        self.assertEqual([e["job_id"] for e in notices.entries(text)], [1, 2])


class PollTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(self.conn, [ToolSpec(WATCH.tool)], on_behalf_of=self.user)
        self.tool = Tool.objects.get(connection=self.conn, name=WATCH.tool)

    def classify(self, value="read"):
        classify_tool(self.tool, value, by_user=self.user)

    def poll(self, client):
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return notices.poll_watch(WATCH, on_behalf_of=self.user)

    def test_schedule_is_registered(self):
        self.assertEqual(
            wanted()["jeeves:notices"]["func"], "jeeves.orchestration.jobs.poll_notices"
        )

    def test_unclassified_tool_is_not_called(self):
        client = FakeClient(structured([case()]))
        self.assertIsNone(self.poll(client))
        self.assertEqual(client.calls, [])
        self.assertFalse(ToolInvocation.objects.exists())

    def test_write_classified_tool_is_never_called_by_a_watch(self):
        self.classify("write")
        client = FakeClient(structured([case()]))
        self.assertIsNone(self.poll(client))
        self.assertEqual(client.calls, [])

    def test_missing_or_disabled_connection_is_skipped(self):
        self.classify()
        self.conn.enabled = False
        self.conn.save()
        self.assertIsNone(self.poll(FakeClient(structured([case()]))))

    def test_poll_opens_updates_and_resolves(self):
        self.classify()
        self.assertEqual(self.poll(FakeClient(structured([case(1), case(2)]))), (2, 0))
        self.assertEqual(notices.open_notices(self.user).count(), 2)
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.notices_synced").exists())

        # Same answer again: nothing new, nothing audited.
        audits = AuditEntry.objects.filter(action="orchestration.notices_synced").count()
        self.assertEqual(self.poll(FakeClient(structured([case(1), case(2)]))), (0, 0))
        self.assertEqual(
            AuditEntry.objects.filter(action="orchestration.notices_synced").count(), audits
        )

        # Job 2 was merged in Agira: it disappears from Jeeves.
        self.assertEqual(self.poll(FakeClient(structured([case(1)]))), (0, 1))
        self.assertEqual(
            list(notices.open_notices(self.user).values_list("key", flat=True)),
            ["1:merge_missing"],
        )

        # Comes back (e.g. PR reopened): the same notice is reopened.
        self.assertEqual(self.poll(FakeClient(structured([case(1), case(2)]))), (1, 0))
        self.assertEqual(Notice.objects.count(), 2)

    def test_failed_call_keeps_notices(self):
        self.classify()
        self.poll(FakeClient(structured([case(1)])))
        self.assertIsNone(self.poll(FakeClient(error=McpError("down", error_type="http"))))
        self.assertIsNone(self.poll(FakeClient(ToolResult(is_error=True, texts=["boom"]))))
        self.assertEqual(notices.open_notices(self.user).count(), 1)

    def test_unreadable_answer_does_not_resolve_everything(self):
        self.classify()
        self.poll(FakeClient(structured([case(1)])))
        self.assertIsNone(self.poll(FakeClient(structured([{"unexpected": True}]))))
        self.assertEqual(notices.open_notices(self.user).count(), 1)

    def test_empty_answer_resolves_all(self):
        self.classify()
        self.poll(FakeClient(structured([case(1)])))
        self.assertEqual(self.poll(FakeClient(structured([]))), (0, 1))
        self.assertEqual(notices.open_notices(self.user).count(), 0)

    def test_open_notice_counts_as_needs_you(self):
        self.classify()
        self.poll(FakeClient(structured([case(1)])))
        core = dashboard.core(self.user)
        self.assertEqual(core["state"], "needs")
        self.assertEqual(core["needs"], 1)


@override_settings(LANGUAGE_CODE="de")
class NoticeViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(conn, [ToolSpec(WATCH.tool)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "read", by_user=self.user)
        client = FakeClient(structured([case(769)]))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            notices.poll_watch(WATCH, on_behalf_of=self.user)

    def test_home_shows_notice_under_braucht_dich_with_links(self):
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, "Abhol- und Quittungs-API")
        self.assertContains(response, 'href="https://agira.example.com/claude-queue/769/"')
        self.assertContains(response, 'href="https://github.com/o/r/pull/43"')
        self.assertContains(response, "Hinweis aus Agira Agent Queue")
        self.assertEqual(response.context["decisions"]["count"], 1)
        self.assertNotContains(response, "Nichts offen. Alles erledigt.")

    def test_needs_card_refreshes_itself(self):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, f'hx-get="{reverse("web:live_needs")}"')
        live = self.client.get(reverse("web:live_needs"))
        self.assertContains(live, "Abhol- und Quittungs-API")
        self.assertEqual(live.context["decisions"]["count"], 1)
        Notice.objects.update(resolved_at="2026-12-13T08:00:00Z")
        live = self.client.get(reverse("web:live_needs"))
        self.assertContains(live, "Nichts offen. Alles erledigt.")
        self.assertNotContains(live, "<html")

    def test_inbox_lists_notices(self):
        self.assertContains(self.client.get(reverse("web:inbox")), "Hinweise aus Fachanwendungen")

    def test_resolved_notice_is_gone(self):
        Notice.objects.update(resolved_at="2026-12-13T08:00:00Z")
        response = self.client.get(reverse("web:home"))
        self.assertNotContains(response, "Abhol- und Quittungs-API")
        self.assertContains(response, "Nichts offen. Alles erledigt.")

    def test_other_users_notices_are_not_shown(self):
        Notice.objects.update(on_behalf_of=get_user_model().objects.create_user("other"))
        self.assertNotContains(self.client.get(reverse("web:home")), "Abhol- und Quittungs-API")


class NoticesOnlyReadToolsContract(SimpleTestCase):
    """Notices come from read tools only, without a model (ADR 0036). Never removed."""

    def test_watch_calls_only_tools_classified_as_read(self):
        source = inspect.getsource(notices._callable_read_tool)
        self.assertIn("Tool.Classification.READ", source)

    def test_no_model_call(self):
        self.assertNotIn("jeeves.ai", inspect.getsource(notices))
