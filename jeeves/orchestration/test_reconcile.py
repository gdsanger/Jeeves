import inspect
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import reconcile
from jeeves.orchestration.models import Autonomy, Event
from jeeves.rules.models import Rule


class FakeClient:
    """Answers the read check with ``cases`` and records every write."""

    def __init__(self, cases, write_result=None, check_error=None):
        self.cases, self.check_error, self.calls = cases, check_error, []
        self.write_result = write_result or ToolResult(
            is_error=False, texts=[], structured={"recorded": True}
        )

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == reconcile.CHECK_TOOL:
            if self.check_error:
                raise self.check_error
            return ToolResult(is_error=False, texts=[], structured={"result": self.cases})
        return self.write_result


def case(job_id, state="merged", pr=43):
    return {"job_id": job_id, "pr_number": pr, "github_state": state, "error": None}


class ReconcileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(
            self.conn,
            [ToolSpec(reconcile.CHECK_TOOL), ToolSpec(reconcile.ACTION_TOOL)],
            on_behalf_of=self.user,
        )

    def classify(self, check="read", action="write"):
        classify_tool(Tool.objects.get(name=reconcile.CHECK_TOOL), check, by_user=self.user)
        classify_tool(Tool.objects.get(name=reconcile.ACTION_TOOL), action, by_user=self.user)

    def run_with(self, client):
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            return reconcile.reconcile_agira_merges(on_behalf_of=self.user)

    def test_nothing_happens_until_both_tools_are_classified(self):
        client = FakeClient([case(769)])
        self.assertEqual(self.run_with(client), [])
        classify_tool(Tool.objects.get(name=reconcile.CHECK_TOOL), "read", by_user=self.user)
        self.assertEqual(self.run_with(client), [])
        self.assertEqual(client.calls, [])

    def test_wrongly_classified_tools_are_not_used(self):
        self.classify(check="write", action="read")
        client = FakeClient([case(769)])
        self.assertEqual(self.run_with(client), [])
        self.assertEqual(client.calls, [])

    def test_merged_job_is_recorded_once_by_rule(self):
        self.classify()
        client = FakeClient([case(769), case(770, state="open"), case(771, state=None)])
        [proposal] = self.run_with(client)
        self.assertEqual(proposal.status, Proposal.Status.EXECUTED)
        self.assertEqual(proposal.category, "A")
        self.assertEqual(proposal.skill, reconcile.SKILL)
        self.assertIn("PR #43", proposal.title)
        self.assertEqual(proposal.actions[0]["arguments"], {"job_id": 769})
        self.assertIn((reconcile.ACTION_TOOL, {"job_id": 769}), client.calls)
        self.assertEqual(ActionExecution.objects.get().status, ActionExecution.Status.OK)

        # Next run: GitHub still says merged (webhook may lag), but no second proposal.
        client = FakeClient([case(769)])
        self.assertEqual(self.run_with(client), [])
        self.assertEqual(client.calls, [(reconcile.CHECK_TOOL, {})])
        self.assertEqual(Proposal.objects.count(), 1)
        self.assertEqual(Event.objects.filter(type=reconcile.EVENT_TYPE).count(), 1)

    def test_emergency_stop_leaves_the_proposal_pending(self):
        self.classify()
        Autonomy.objects.update_or_create(pk=1, defaults={"paused": True})
        client = FakeClient([case(769)])
        [proposal] = self.run_with(client)
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertNotIn(reconcile.ACTION_TOOL, [name for name, _ in client.calls])

    def test_a_rule_can_require_approval(self):
        self.classify()
        Rule.objects.create(name="Merges prüfen", skill=reconcile.SKILL, effect={"category": "C"})
        [proposal] = self.run_with(FakeClient([case(769)]))
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)

    def test_refused_record_fails_and_is_not_retried(self):
        self.classify()
        refused = ToolResult(is_error=True, texts=["PR #43 ist auf GitHub nicht gemergt"])
        [proposal] = self.run_with(FakeClient([case(769)], write_result=refused))
        self.assertEqual(proposal.status, Proposal.Status.FAILED)
        client = FakeClient([case(769)])
        self.assertEqual(self.run_with(client), [])
        self.assertNotIn(reconcile.ACTION_TOOL, [name for name, _ in client.calls])

    def test_failed_check_does_nothing(self):
        self.classify()
        client = FakeClient([], check_error=McpError("down", error_type="HTTP 502"))
        self.assertEqual(self.run_with(client), [])
        self.assertFalse(Proposal.objects.exists())

    def test_unreadable_entries_are_ignored(self):
        self.assertEqual(
            reconcile._merged_jobs(
                [
                    {"job_id": "1", "github_state": "merged"},
                    {"job_id": True, "github_state": "merged"},
                    "x",
                    case(5),
                ]
            ),
            [{"job_id": 5, "pr_number": 43}],
        )


class ReconcileOnlyThroughDeclaredActionsContract(SimpleTestCase):
    """The reconciler writes only through an approved proposal, without a model (ADR 0038)."""

    def test_write_goes_through_approvals_and_no_model(self):
        source = inspect.getsource(reconcile)
        self.assertNotIn("jeeves.ai", source)
        self.assertIn("approvals.create", source)
        self.assertNotIn(
            "ACTION_TOOL,", inspect.getsource(reconcile.reconcile_agira_merges)
        )  # the write tool is never called directly
