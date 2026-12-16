"""The chat mail over MCP and on the proposal page (ADR 0074)."""

from django.urls import reverse

from jeeves.mcp_server import tools as mcp_tools
from jeeves.orchestration.test_outgoing_mail import Base


class PageAndMcpTests(Base):
    def test_proposal_page_shows_sender_recipient_and_that_it_sends(self):
        proposal = self.propose(to="sarah@example.org", subject="Termin", context="gds")
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn("Mail aus dem Chat", page)
        self.assertIn("ca@gds.example", page)
        self.assertIn("sarah@example.org", page)
        self.assertIn("Senden lässt sich nicht rückgängig machen", page)
        self.assertIn("data-mail-editor", page)

    def test_mcp_tool_returns_the_review_link_and_asks_when_unclear(self):
        result = mcp_tools.propose_mail(
            self.user, kind="new", text="Hallo", to="a@example.org", subject="x", context="privat"
        )
        self.assertEqual(result["from"], "privat@example.org")
        self.assertTrue(result["review_url"].endswith(f"/eingang/{result['proposal_id']}/"))
        with self.assertRaises(mcp_tools.ToolError) as caught:
            mcp_tools.propose_mail(
                self.user, kind="new", text="Hallo", to="a@example.org", subject="x"
            )
        self.assertIn("Christian fragen", caught.exception.hint)
        self.assertIn("ca@gds.example", caught.exception.hint)

    def test_mcp_lists_the_senders_with_their_contexts(self):
        senders = {s["address"]: s for s in mcp_tools.list_mail_senders(self.user)}
        self.assertEqual(senders["ca@gds.example"]["contexts"], ["gds"])
        self.assertEqual(senders["ca@gds.example"]["connection"], "m365gds")
        self.assertTrue(senders["ca@example.org"]["signature"])
        self.assertFalse(senders["privat@example.org"]["signature"])

    def test_no_mcp_tool_sends_by_itself(self):
        # Only ``propose_mail`` writes mail, and it only creates a proposal (ADR 0074).
        names = {t.name for t in mcp_tools.REGISTRY}
        self.assertFalse({n for n in names if n.startswith("send")})
