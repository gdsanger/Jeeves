"""Support cases through the Jeeves MCP server (ADR 0078)."""

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.mcp_server import tools as mcp_tools
from jeeves.orchestration.models import SupportCase
from jeeves.orchestration.test_support import SupportBase, envelope
from jeeves.orchestration.test_support_area import REPLY
from jeeves.orchestration.tests import Jobs


class SupportMcpTests(SupportBase):
    def test_mcp_creates_reads_asks_and_edits_a_case(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(REPLY)])):
            with self.captureOnCommitCallbacks(execute=True):
                created = mcp_tools.create_support_case(
                    self.user, "Frage aus dem Chat", product="Agira", agira_item=12
                )
            q.drain()
            case = SupportCase.objects.get(pk=created["case_id"])
            self.assertEqual(case.origin, SupportCase.Origin.CHAT)
            self.assertTrue(created["url"].endswith(f"/support/{case.pk}/"))
            with self.captureOnCommitCallbacks(execute=True):
                mcp_tools.ask_support_case(self.user, case.pk, "Und was ist mit Version 5?")
            q.drain()
        read = mcp_tools.get_support_case(self.user, case.pk)
        self.assertEqual(read["status"], "ready")
        self.assertEqual(read["agira_item"], 12)
        self.assertEqual(read["conversation"][-1]["role"], "jeeves")
        mcp_tools.update_support_case(self.user, case.pk, issue_title="Aus dem Chat veredelt")
        self.assertEqual(
            mcp_tools.list_support_cases(self.user)[0]["title"], "Aus dem Chat veredelt"
        )
        other = type(self.user).objects.create_user("fremd")
        with self.assertRaises(mcp_tools.ToolError):
            mcp_tools.get_support_case(other, case.pk)
        with self.assertRaises(mcp_tools.ToolError):
            mcp_tools.create_support_case(self.user, " ")
        with self.assertRaises(mcp_tools.ToolError) as ctx:
            mcp_tools.research_support_case(self.user, case.pk)
        self.assertIn("missing_rule", ctx.exception.hint)
