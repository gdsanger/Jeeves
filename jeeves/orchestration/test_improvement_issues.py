from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import improvement_issues, improvements
from jeeves.orchestration.models import CapabilityGap, ImprovementProposal

REPO = "gdsanger/Jeeves"
BRIEF = "Im Vorgang eine bestätigte Vertragsfrist anzeigen."


@override_settings(JEEVES_IMPROVEMENT_GITHUB_REPO=REPO)
class ImprovementIssueTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.user = users.objects.create_user(username="christian")
        self.other = users.objects.create_user(username="other")
        gap = CapabilityGap.objects.create(
            on_behalf_of=self.user, title="Vertragsfristen", normalized_title="vertragsfristen"
        )
        self.improvement = ImprovementProposal.objects.create(
            gap=gap, on_behalf_of=self.user, title=gap.title, brief=BRIEF, status="approved"
        )
        self.connection = Connection.objects.create(
            slug="github-issues",
            kind=Connection.Kind.GITHUB_ISSUES,
            secret_encrypted="tests-replace-the-client",
            config={"repos": [REPO]},
        )
        self.tool = Tool.objects.create(
            connection=self.connection,
            name="create_issue",
            classification=Tool.Classification.WRITE,
        )
        self.client.force_login(self.user)

    def prepare(self):
        return improvement_issues.prepare(
            self.improvement.pk, user=self.user, expected_revision=self.improvement.revision
        )

    def approve(self, approval, client):
        with patch("jeeves.connections.tools.client_for", return_value=client):
            return self.client.post(
                reverse("web:proposal_approve", args=[approval.pk]),
                {"fingerprint": approval.fingerprint},
            )

    def test_only_the_approved_text_is_sent_once_and_link_is_built_from_number(self):
        values = {
            "expected_outcome": "Vertragsfristen erscheinen im Vorgang.",
            "verification_check": "Zehn Verträge prüfen.",
            "baseline": "Vier fehlende Fristen.",
            "observation_window": "14 Tage nach Bereitstellung",
        }
        plan = improvements.save_verification_plan(
            self.improvement.pk, user=self.user, expected_revision=0, **values
        )
        client = Mock()
        client.call_tool.return_value = ToolResult(
            is_error=False,
            structured={"repo": REPO.lower(), "number": 42, "url": "https://wrong.example"},
        )
        with patch("jeeves.connections.tools.client_for", return_value=client):
            approval = self.prepare()
            self.assertEqual(self.prepare(), approval)
            client.call_tool.assert_not_called()
        self.assertEqual(approval.category, "C")
        self.assertEqual(approval.actions[0]["target_args"], ["repo"])
        self.assertEqual(approval.run_urn, str(self.improvement.urn))
        view = self.client.get(reverse("web:proposal", args=[approval.pk]))
        self.assertContains(view, BRIEF)
        self.assertContains(view, REPO)
        self.assertNotContains(view, reverse("web:proposal_correct", args=[approval.pk]))
        self.client.post(
            reverse("web:proposal_correct", args=[approval.pk]),
            {"action_index": 0, "arguments": '{"title":"Changed"}'},
        )
        approval.refresh_from_db()
        expected = {"repo": REPO, "title": self.improvement.title, "body": BRIEF}
        self.assertEqual(approval.actions[0]["arguments"], expected)
        self.approve(approval, client)
        self.approve(approval, client)
        client.call_tool.assert_called_once_with("create_issue", expected)
        detail_url = reverse("web:improvement", args=[self.improvement.pk])
        detail = self.client.get(detail_url)
        issue_url = f"https://github.com/{REPO}/issues/42"
        self.assertContains(detail, issue_url)
        self.assertNotContains(detail, "wrong.example")

        updated_fields = {**values, "observation_window": "21 Tage nach Bereitstellung"}
        response = self.client.post(
            reverse("web:improvement_plan", args=[self.improvement.pk]),
            {"plan-revision": plan.revision, **{f"plan-{k}": v for k, v in updated_fields.items()}},
            follow=True,
        )
        self.assertContains(response, issue_url)
        self.assertContains(response, updated_fields["observation_window"])
        plan.refresh_from_db()
        self.assertEqual(plan.observation_window, updated_fields["observation_window"])
        self.improvement.refresh_from_db()
        self.assertEqual(self.improvement.revision, detail.context["proposal"].revision)
        client.call_tool.assert_called_once_with("create_issue", expected)
        with self.assertRaisesRegex(improvement_issues.HandoffError, "blocked"):
            self.prepare()

    def test_missing_configuration_stale_revision_and_ownership_are_rejected(self):
        with self.settings(JEEVES_IMPROVEMENT_GITHUB_REPO=""):
            with self.assertRaisesRegex(improvement_issues.HandoffError, "repo"):
                self.prepare()
        self.tool.classification = Tool.Classification.READ
        self.tool.save(update_fields=["classification"])
        with self.assertRaisesRegex(improvement_issues.HandoffError, "connection"):
            self.prepare()
        with self.assertRaisesRegex(improvement_issues.HandoffError, "stale"):
            improvement_issues.prepare(self.improvement.pk, user=self.user, expected_revision=99)
        self.client.force_login(self.other)
        response = self.client.post(
            reverse("web:improvement_issue_prepare", args=[self.improvement.pk]),
            {"revision": self.improvement.revision},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Proposal.objects.exists())

    def test_reopening_requires_pending_approval_to_be_closed_first(self):
        approval = self.prepare()
        with self.assertRaisesRegex(improvements.ReviewError, "issue_active"):
            improvements.review(
                self.improvement.pk,
                user=self.user,
                action="reopen",
                expected_revision=self.improvement.revision,
            )
        self.client.post(reverse("web:proposal_reject", args=[approval.pk]))
        reopened = improvements.review(
            self.improvement.pk,
            user=self.user,
            action="reopen",
            expected_revision=self.improvement.revision,
        )
        self.assertEqual(reopened.status, ImprovementProposal.Status.DRAFT)
        with self.assertRaisesRegex(improvement_issues.HandoffError, "stale"):
            self.prepare()

    def test_ambiguous_failure_cannot_create_a_second_issue(self):
        approval = self.prepare()
        client = Mock()
        client.call_tool.return_value = ToolResult(
            is_error=True, structured={"error": "unreachable"}
        )
        self.approve(approval, client)
        self.assertEqual(improvement_issues.state(self.improvement)["status"], "uncertain")
        with self.assertRaisesRegex(improvement_issues.HandoffError, "blocked"):
            self.prepare()
        client.call_tool.assert_called_once()

    def test_a_definite_tool_gate_refusal_can_be_prepared_again(self):
        approval = self.prepare()
        self.connection.daily_write_limit = 0
        self.connection.save(update_fields=["daily_write_limit"])
        client = Mock()
        self.approve(approval, client)
        self.assertEqual(approval.executions.get().status, ActionExecution.Status.REFUSED)
        self.assertEqual(improvement_issues.state(self.improvement)["status"], "ready")
        response = self.client.post(reverse("web:proposal_repropose", args=[approval.pk]))
        self.assertRedirects(response, reverse("web:improvement", args=[self.improvement.pk]))
        self.assertEqual(Proposal.objects.count(), 1)
        fresh = self.prepare()
        self.assertNotEqual(fresh.pk, approval.pk)
        self.assertEqual(fresh.status, Proposal.Status.PENDING)
        client.call_tool.assert_not_called()

    def post(self):
        return self.client.post(
            reverse("web:improvement_issue_prepare", args=[self.improvement.pk]),
            {"revision": self.improvement.revision},
            follow=True,
        )

    def test_each_missing_piece_is_named_with_a_link(self):
        self.tool.classification = Tool.Classification.READ
        self.tool.save(update_fields=["classification"])
        self.assertEqual(improvement_issues.setup_state(REPO), (self.connection, "tool"))
        response = self.post()
        self.assertContains(response, "nicht als schreibend")
        self.assertContains(response, reverse("web:connections"))

        Connection.objects.filter(pk=self.connection.pk).update(secret_encrypted="")
        self.assertEqual(improvement_issues.setup_state(REPO)[1], "secret")
        self.assertContains(self.post(), "noch kein Token")

        Connection.objects.filter(pk=self.connection.pk).update(config={"repos": ["other/x"]})
        self.assertEqual(improvement_issues.setup_state(REPO), (None, "missing"))
        response = self.post()
        self.assertContains(response, "Issues: Read")
        self.assertContains(response, "&quot;owners&quot;: [&quot;gdsanger&quot;]")
