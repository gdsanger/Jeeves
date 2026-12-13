import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import notices, sentry
from jeeves.orchestration.models import Notice, Task
from jeeves.orchestration.service import OfferError

WATCH = next(w for w in notices.WATCHES if w.source == "sentry")


def issue(short_id="JEEVES-1A", **extra):
    return {
        "shortId": short_id,
        "title": "TypeError: 'NoneType' object is not subscriptable",
        "culprit": "jeeves.orchestration.mail in sync_mailbox",
        "project": {"slug": "jeeves", "name": "Jeeves"},
        "level": "error",
        "count": "12",
        "userCount": 1,
        "permalink": f"https://angerlabs.sentry.io/issues/{short_id}/",
        **extra,
    }


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ParserTests(TestCase):
    def test_issue_becomes_notice_with_code_built_data(self):
        data = notices.parse_sentry_issue(issue())
        self.assertEqual(data.key, "JEEVES-1A")
        self.assertEqual(data.reason, "Error")
        self.assertEqual(
            data.detail,
            "JEEVES-1A · jeeves · jeeves.orchestration.mail in sync_mailbox · 12× gesehen · "
            "1 Nutzer",
        )
        self.assertEqual(data.url, "https://angerlabs.sentry.io/issues/JEEVES-1A/")
        self.assertEqual(data.data["short_id"], "JEEVES-1A")
        self.assertEqual(data.data["project"], "jeeves")

    def test_other_field_names_are_read_too(self):
        data = notices.parse_sentry_issue(
            {"issueId": "KIGIS-7", "title": "x", "project": "kigis", "url": "https://s/i/7"}
        )
        self.assertEqual(
            (data.key, data.data["project"], data.url), ("KIGIS-7", "kigis", "https://s/i/7")
        )

    def test_unreadable_issue_and_unsafe_link_are_dropped(self):
        self.assertIsNone(notices.parse_sentry_issue({"title": "ohne Kennung"}))
        self.assertIsNone(notices.parse_sentry_issue(issue(short_id="a b/../c")))
        self.assertEqual(notices.parse_sentry_issue(issue(permalink="javascript:x")).url, "")

    def test_entries_unwrap_the_issue_list(self):
        wrapped = {"query": "is:unresolved", "issues": [issue()]}
        structured = ToolResult(is_error=False, texts=[], structured=wrapped)
        text = ToolResult(is_error=False, texts=[json.dumps(wrapped)])
        for result in (structured, text):
            self.assertEqual(notices.entries(result, "issues"), [issue()])


class PollTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="Sentry", slug="sentry", kind="mcp", config={"organization": "angerlabs"}
        )
        sync_tools(self.conn, [ToolSpec(WATCH.tool)], on_behalf_of=self.user)

    def poll(self, issues):
        client = FakeClient(ToolResult(is_error=False, texts=[], structured={"issues": issues}))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = notices.poll_watch(WATCH, on_behalf_of=self.user)
        return outcome, client

    def test_nothing_is_called_until_search_is_classified_read(self):
        outcome, client = self.poll([issue()])
        self.assertIsNone(outcome)
        self.assertEqual(client.calls, [])

    def test_unresolved_issues_become_notices_and_disappear_when_resolved(self):
        classify_tool(Tool.objects.get(name=WATCH.tool), "read", by_user=self.user)
        outcome, client = self.poll([issue(), issue("JEEVES-1B")])
        self.assertEqual(outcome, (2, 0))
        self.assertEqual(
            client.calls[0][1],
            {
                "query": "is:unresolved",
                "period": "14d",
                "limit": 25,
                "sort": "date",
                "organizationSlug": "angerlabs",
            },
        )
        notice = Notice.objects.get(key="JEEVES-1A")
        self.assertEqual((notice.source, notice.data["project"]), ("sentry", "jeeves"))
        self.assertEqual(self.poll([issue("JEEVES-1B")])[0], (0, 1))
        self.assertIsNotNone(Notice.objects.get(key="JEEVES-1A").resolved_at)

    def test_configured_query_replaces_the_default(self):
        classify_tool(Tool.objects.get(name=WATCH.tool), "read", by_user=self.user)
        self.conn.config = {"sentry_query": "is:unresolved level:error", "project": "jeeves"}
        self.conn.save()
        _, client = self.poll([])
        self.assertEqual(client.calls[0][1]["query"], "is:unresolved level:error")
        self.assertEqual(client.calls[0][1]["projectSlugOrId"], "jeeves")
        self.assertNotIn("organizationSlug", client.calls[0][1])


class AnalyseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        data = notices.parse_sentry_issue(issue())
        self.notice = Notice.objects.create(
            source="sentry",
            key=data.key,
            title=data.title,
            data=data.data,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    def analyse(self):
        with mock.patch("jeeves.orchestration.service.async_task"):
            with self.captureOnCommitCallbacks(execute=True):
                return sentry.analyse(self.notice, by_user=self.user)

    def test_click_starts_one_skill_task_with_code_built_inputs(self):
        task = self.analyse()
        self.assertEqual((task.kind, task.name, task.origin), ("skill", "sentry-to-agira", "user"))
        self.assertEqual(
            task.inputs,
            {
                "sentry_issue": "JEEVES-1A",
                "title": "TypeError: 'NoneType' object is not subscriptable",
                "sentry_project": "jeeves",
                "sentry_culprit": "jeeves.orchestration.mail in sync_mailbox",
                "sentry_url": "https://angerlabs.sentry.io/issues/JEEVES-1A/",
            },
        )
        self.assertEqual(task.origin_urn, f"jeeves:notice:{self.notice.pk}")
        self.assertEqual(self.notice.analysis, task)

    def test_second_click_starts_nothing_until_the_first_run_failed(self):
        task = self.analyse()
        with self.assertRaises(OfferError) as ctx:
            self.analyse()
        self.assertEqual(ctx.exception.reason, "already_analysed")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
        self.assertNotEqual(self.analyse().pk, task.pk)

    def test_resolved_or_foreign_notice_is_refused(self):
        other = Notice.objects.create(
            source="agira-queue",
            key="1:x",
            title="x",
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )
        with self.assertRaises(OfferError):
            sentry.analyse(other, by_user=self.user)
        self.notice.resolved_at = timezone.now()
        with self.assertRaises(OfferError):
            sentry.analyse(self.notice, by_user=self.user)
        self.assertFalse(Task.objects.exists())

    def test_button_on_the_dashboard_starts_the_analysis(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:home")).content.decode()
        self.assertIn(reverse("web:notice_analyse", args=[self.notice.pk]), page)
        with mock.patch("jeeves.orchestration.service.async_task"):
            response = self.client.post(reverse("web:notice_analyse", args=[self.notice.pk]))
        self.assertRedirects(response, reverse("web:home"), fetch_redirect_response=False)
        self.assertEqual(Task.objects.get().name, "sentry-to-agira")
        page = self.client.get(reverse("web:home")).content.decode()
        self.assertIn("Analyse läuft", page)
        self.assertNotIn(reverse("web:notice_analyse", args=[self.notice.pk]), page)
