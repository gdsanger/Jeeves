"""A support case follows its Agira issue (ADR 0097): linked by code from the executed proposal or
by the person, status read only through Agira's read tool, shown without calling Agira."""

import inspect
import json
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import notices, support, support_agira
from jeeves.orchestration.models import Notice, SupportCase
from jeeves.orchestration.schedules import SYSTEM
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.test_support import SupportBase

BASE = "https://agira.example.com"


def item(item_id=501, status="Working", **extra):
    payload = {
        "id": item_id,
        "title": "Export liefert leere Datei",
        "description": "lang " * 10,
        "status": status,
        "project_id": 4,
        "updated_at": "2026-12-16T09:00:00+00:00",
        **extra,
    }
    return ToolResult(is_error=False, texts=[json.dumps(payload)], structured=payload)


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class SupportAgiraBase(SupportBase):
    def setUp(self):
        super().setUp()
        self.agira = Connection.objects.get(slug="agira")
        self.get_item = Tool.objects.create(
            connection=self.agira,
            name="get_item",
            schema_hash="x",
            classification=Tool.Classification.READ,
        )

    def created(self, output=None):
        """A worked-out case whose issue proposal ran and created item 501 in Agira."""
        case = self.worked_out()
        self.rule(agira_project=4, agira_type=2, github_repo="gdsanger/Agira")
        proposal = support.propose_issue(case, by_user=self.user)
        Proposal.objects.filter(pk=proposal.pk).update(status=Proposal.Status.APPROVED)
        proposal.refresh_from_db()
        result = output or item(status="Inbox")
        approvals.execute(proposal, client_factory=lambda _c: FakeClient(result))
        case.refresh_from_db()
        return case

    def read(self, result):
        return mock.patch.object(support_agira, "call_tool", return_value=result)


class LinkTests(SupportAgiraBase):
    def test_the_created_issue_is_linked_from_the_action_output(self):
        case = self.created()
        self.assertIsNone(case.agira_issue)
        self.assertTrue(support_agira.link_created_issue(case))
        self.assertEqual(case.agira_issue, 501)
        self.assertEqual(case.agira_issue_origin, SupportCase.AgiraOrigin.CREATED)
        self.assertEqual(case.tracked_item, 501)
        self.assertTrue(
            AuditEntry.objects.filter(action="orchestration.support_agira_linked").exists()
        )
        # Once linked, no second issue from the same case.
        with self.assertRaises(OfferError) as ctx:
            support.propose_issue(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "already_linked")

    def test_a_long_item_answer_still_yields_its_id(self):
        case = self.created(output=item(description="x" * 30_000))
        support_agira.link_created_issue(case)
        self.assertEqual(case.agira_issue, 501)

    def test_nothing_is_linked_before_the_proposal_ran(self):
        case = self.worked_out()
        self.rule(agira_project=4, agira_type=2, github_repo="gdsanger/Agira")
        support.propose_issue(case, by_user=self.user)
        self.assertFalse(support_agira.link_created_issue(case))
        self.assertEqual(support_agira.link_created_issues(), 0)

    def test_a_failed_proposal_links_nothing(self):
        result = ToolResult(is_error=True, texts=["boom"], structured=None)
        case = self.created(output=result)
        self.assertEqual(support.issue_proposal(case).status, Proposal.Status.FAILED)
        self.assertFalse(support_agira.link_created_issue(case))

    def test_the_persons_link_wins_over_the_created_one(self):
        case = self.created()
        with self.captureOnCommitCallbacks(execute=False):
            support_agira.link(case, 77, by_user=self.user)
        case.refresh_from_db()
        self.assertFalse(support_agira.link_created_issue(case))
        self.assertEqual(case.agira_issue, 77)
        self.assertEqual(case.agira_issue_origin, SupportCase.AgiraOrigin.LINKED)

    def test_link_checks_the_number_and_unlink_keeps_the_reference(self):
        case = self.worked_out()
        for bad in (0, -3, True, "12"):
            with self.assertRaises(OfferError):
                support_agira.link(case, bad, by_user=self.user)
        SupportCase.objects.filter(pk=case.pk).update(agira_item=12)
        case.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=False):
            support_agira.link(case, 77, by_user=self.user)
        case.refresh_from_db()
        self.assertEqual(case.tracked_item, 77)
        with self.captureOnCommitCallbacks(execute=False):
            case = support_agira.unlink(case, by_user=self.user)
        self.assertIsNone(case.agira_issue)
        self.assertEqual(case.tracked_item, 12)


class TrackTests(SupportAgiraBase):
    def linked(self, item_id=501):
        case = self.worked_out()
        SupportCase.objects.filter(pk=case.pk).update(
            agira_issue=item_id, agira_issue_origin="linked"
        )
        case.refresh_from_db()
        return case

    def test_status_changes_are_stored_with_their_history(self):
        case = self.linked()
        with self.read(item(status="Inbox")) as call:
            self.assertTrue(support_agira.track(case, connection=self.agira))
        self.assertEqual(call.call_args.args[1:3], ("get_item", {"item_id": 501}))
        case.refresh_from_db()
        self.assertEqual(case.agira_status, "Inbox")
        self.assertEqual(case.agira_title, "Export liefert leere Datei")
        self.assertIsNotNone(case.agira_updated_at)
        with self.read(item(status="Inbox")):
            self.assertFalse(support_agira.track(case, connection=self.agira))
        with self.read(item(status="Working")):
            self.assertTrue(support_agira.track(case, connection=self.agira))
        case.refresh_from_db()
        self.assertEqual([h["status"] for h in case.agira_history], ["Inbox", "Working"])
        self.assertEqual(
            AuditEntry.objects.filter(action="orchestration.support_agira_status").count(), 2
        )

    def test_a_failed_read_keeps_the_last_status(self):
        case = self.linked()
        with self.read(item(status="Working")):
            support_agira.track(case, connection=self.agira)
        cases = (
            (ToolResult(is_error=True, texts=["Item not found"], structured=None), "not_found"),
            (item(item_id=999), "unreadable"),
            (item(status="Gone"), "unreadable"),
        )
        for result, error in cases:
            with self.read(result):
                support_agira.track(case, connection=self.agira)
            case.refresh_from_db()
            self.assertEqual((case.agira_status, case.agira_error), ("Working", error))
        with mock.patch.object(support_agira, "call_tool", side_effect=McpError("x")):
            support_agira.track(case, connection=self.agira)
        case.refresh_from_db()
        self.assertEqual((case.agira_status, case.agira_error), ("Working", "mcp"))

    def test_run_reads_only_with_a_read_tool(self):
        case = self.linked()
        Tool.objects.filter(pk=self.get_item.pk).update(classification=Tool.Classification.WRITE)
        with self.read(item()) as call:
            self.assertEqual(support_agira.run()["read"], 0)
        call.assert_not_called()
        case.refresh_from_db()
        self.assertEqual(case.agira_status, "")

    def test_refresh_needs_an_item_and_a_read_tool(self):
        case = self.worked_out()
        with self.assertRaises(OfferError) as ctx:
            support_agira.refresh(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "no_agira_item")
        case = self.linked()
        Tool.objects.filter(pk=self.get_item.pk).update(classification=Tool.Classification.WRITE)
        with self.assertRaises(OfferError) as ctx:
            support_agira.refresh(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "agira_not_readable")

    def test_run_links_then_reads_followed_cases(self):
        case = self.created()
        with self.read(item(status="Inbox")) as call:
            outcome = support_agira.run()
        self.assertEqual(outcome, {"linked": 1, "read": 1, "changed": 1})
        self.assertEqual(call.call_args.args[2], {"item_id": 501})
        case.refresh_from_db()
        self.assertEqual(case.agira_status, "Inbox")

    def test_closed_cases_are_followed_until_the_issue_is_closed(self):
        case = self.linked()
        SupportCase.objects.filter(pk=case.pk).update(status=SupportCase.Status.CLOSED)
        self.assertIn(case, support_agira.followed_cases())
        SupportCase.objects.filter(pk=case.pk).update(agira_status="Closed")
        self.assertNotIn(case, support_agira.followed_cases())
        # An open case keeps being read, the issue might be reopened.
        SupportCase.objects.filter(pk=case.pk).update(status=SupportCase.Status.READY)
        self.assertIn(case, support_agira.followed_cases())

    def test_run_stops_starting_reads_after_its_budget(self):
        self.linked()
        clock = mock.Mock()
        clock.monotonic.side_effect = [0, settings.JEEVES_SUPPORT_AGIRA_BUDGET_SECONDS + 1]
        with self.read(item()) as call:
            self.assertEqual(support_agira.run(clock=clock)["read"], 0)
        call.assert_not_called()


class ProgressTests(SupportAgiraBase):
    def case_with(self, status="Working", **fields):
        case = self.worked_out()
        SupportCase.objects.filter(pk=case.pk).update(
            agira_issue=501,
            agira_issue_origin="created",
            agira_status=status,
            agira_status_since=timezone.now(),
            **fields,
        )
        case.refresh_from_db()
        return case

    def notice(self, source, key, data, **extra):
        return Notice.objects.create(
            source=source,
            key=key,
            title="Export liefert leere Datei",
            data=data,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
            **extra,
        )

    def test_no_issue_no_progress(self):
        self.assertIsNone(support_agira.progress(self.worked_out()))

    def test_stage_by_status(self):
        state = support_agira.progress(self.case_with("Review"))
        self.assertEqual(state["waiting_on"], "you")
        self.assertEqual(str(state["label"]), "Klärung")
        state = support_agira.progress(self.case_with("Testing"))
        self.assertTrue(state["answer_hint"])
        self.assertEqual(support_agira.progress(self.case_with(""))["waiting_on"], "unknown")

    def test_a_running_job_and_a_waiting_job_show_where_it_hangs(self):
        case = self.case_with("Working")
        self.notice(
            "agira-jobs",
            "7",
            {"job_id": 7, "item_id": 501, "column": "running", "status": "running"},
            url=f"{BASE}/claude-queue/7/",
            links=[{"label": "PR #12", "url": "https://github.com/x/y/pull/12"}],
        )
        state = support_agira.progress(case)
        self.assertEqual(state["waiting_on"], "agent")
        self.assertEqual(state["pr_url"], "https://github.com/x/y/pull/12")
        self.notice(
            "agira-queue",
            "7:merge_missing",
            {"job_id": 7, "item_id": 501, "column": "merge_missing", "pr_url": "https://pr"},
            reason="Merge fehlt",
        )
        state = support_agira.progress(case)
        self.assertEqual(state["waiting_on"], "you")
        self.assertIn("Merge fehlt", str(state["job_text"]))
        # A job of another item says nothing about this case.
        Notice.objects.all().update(data={"item_id": 999})
        self.assertEqual(support_agira.progress(case)["waiting_on"], "agira")

    def test_item_link_from_the_board(self):
        case = self.case_with()
        self.notice("agira-items", "501", {"id": 501}, url=f"{BASE}/items/501/")
        self.assertEqual(support_agira.progress(case)["url"], f"{BASE}/items/501/")

    def test_mcp_view_of_the_state(self):
        case = self.case_with("Working", agira_history=[{"status": "Working", "at": "x"}])
        state = support_agira.as_dict(case)
        self.assertEqual(state["status"], "Working")
        self.assertEqual(state["waiting_on"], "agira")
        self.assertEqual(state["history"], [])  # an unreadable entry is dropped

    def test_case_page_shows_the_state_without_calling_agira(self):
        case = self.created()
        self.client.force_login(self.user)
        with mock.patch.object(support_agira, "call_tool") as call:
            page = self.client.get(reverse("web:support_case", args=[case.pk]))
        call.assert_not_called()
        self.assertContains(page, "Stand in Agira")
        self.assertContains(page, "#501")
        self.assertNotContains(page, "Issue in Agira vorschlagen")
        case.refresh_from_db()
        self.assertEqual(case.agira_issue, 501)

    def test_link_and_refresh_from_the_page(self):
        case = self.worked_out()
        self.client.force_login(self.user)
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            self.client.post(reverse("web:support_agira_link", args=[case.pk]), {"item": "42"})
        self.assertEqual(len(callbacks), 1)  # one read queued
        case.refresh_from_db()
        self.assertEqual(case.agira_issue, 42)
        with mock.patch.object(support_agira, "async_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("web:support_action", args=[case.pk, "agira-abfragen"]))
        queued.assert_called_once_with(support_agira.JOB_TRACK_ONE, case.pk)


class ContractTests(SimpleTestCase):
    def test_support_agira_reads_only_through_get_item(self):
        # ADR 0097: the tracking calls exactly one tool, Agira's read tool, and writes nothing.
        source = inspect.getsource(support_agira)
        self.assertEqual(source.count("call_tool("), 1)
        self.assertEqual(support_agira.TRACK_TOOL, "get_item")
        self.assertNotIn("approvals.create", source)

    def test_budget_and_one_read_fit_the_cluster_timeout(self):
        self.assertLess(
            settings.JEEVES_SUPPORT_AGIRA_BUDGET_SECONDS + settings.JEEVES_CONNECTION_HTTP_TIMEOUT,
            settings.Q_CLUSTER["timeout"],
        )

    def test_schedule_exists(self):
        self.assertEqual(
            SYSTEM["jeeves:support-agira"]["func"],
            "jeeves.orchestration.jobs.track_support_agira",
        )

    def test_queue_notice_carries_its_item(self):
        data = notices.parse_agira_queue_case(
            {
                "job_id": 7,
                "state": "merge_missing",
                "column": "merge_missing",
                "reason": "Merge fehlt",
                "item": {"id": 501, "title": "X", "url": f"{BASE}/items/501/"},
                "pr_url": "https://github.com/x/y/pull/12",
                "pr_number": 12,
            }
        )
        self.assertEqual(data.data["item_id"], 501)
        self.assertEqual(data.data["pr_url"], "https://github.com/x/y/pull/12")
