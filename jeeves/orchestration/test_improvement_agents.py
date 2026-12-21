"""Agent stages of a published improvement behind the approval gate (ADR 0135)."""

from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections import github_actions
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import improvement_agents, improvement_issues, improvement_tracking
from jeeves.orchestration.models import CapabilityGap, ImprovementProposal

REPO = "gdsanger/Jeeves"
BRIEF = "Im Vorgang eine bestätigte Vertragsfrist anzeigen."


def run_result(role="plan", issue=42, pull=0, run_id=4711):
    return ToolResult(
        is_error=False,
        structured={
            "repo": REPO,
            "role": role,
            "issue": issue,
            "pull": pull,
            "run_id": run_id,
            "url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        },
    )


@override_settings(JEEVES_IMPROVEMENT_GITHUB_REPO=REPO)
class ImprovementAgentTests(TestCase):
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
        issues = Connection.objects.create(
            slug="github-issues",
            kind=Connection.Kind.GITHUB_ISSUES,
            secret_encrypted="tests-replace-the-client",
            config={"repos": [REPO]},
        )
        Tool.objects.create(
            connection=issues, name="create_issue", classification=Tool.Classification.WRITE
        )
        self.actions = Connection.objects.create(
            slug="github-actions",
            kind=Connection.Kind.GITHUB_ACTIONS,
            secret_encrypted="tests-replace-the-client",
            config={"repo": REPO},
        )
        self.tool = Tool.objects.create(
            connection=self.actions,
            name="dispatch_agent",
            classification=Tool.Classification.WRITE,
        )
        self.client.force_login(self.user)

    def approve(self, approval, client, *, as_client=None):
        with patch("jeeves.connections.tools.client_for", return_value=client):
            return (as_client or self.client).post(
                reverse("web:proposal_approve", args=[approval.pk]),
                {"fingerprint": approval.fingerprint},
            )

    def test_cannot_approve_a_review_after_the_pull_is_unlinked(self):
        self.publish()
        self.open_pull()
        approval = self.prepare("review", 5)
        improvement_tracking.unlink_pull(self.improvement, 5, user=self.user)
        client = Mock()
        self.approve(approval, client)
        client.call_tool.assert_not_called()
        approval.refresh_from_db()
        self.assertEqual(approval.status, Proposal.Status.PENDING)

    def test_reclassification_to_read_prevents_a_pending_dispatch(self):
        self.publish()
        approval = self.prepare()
        self.tool.classification = Tool.Classification.READ
        self.tool.save(update_fields=["classification"])
        client = Mock()
        self.approve(approval, client)
        client.call_tool.assert_not_called()
        self.assertEqual(improvement_agents.state(self.improvement, "plan")["status"], "ready")

    def test_config_error_before_send_allows_a_fresh_approval(self):
        self.publish()
        approval = self.prepare()
        self.actions.config = {"repo": "gdsanger/Other"}
        self.actions.save(update_fields=["config"])
        self.approve(approval, github_actions.GitHubActionTools(self.actions))
        execution = approval.executions.get()
        self.assertEqual(execution.error_type, "agent_configuration")
        self.assertEqual(improvement_agents.state(self.improvement, "plan")["status"], "ready")

    def publish(self):
        """The J24 step: an approved issue in the improvement repository."""
        approval = improvement_issues.prepare(
            self.improvement.pk, user=self.user, expected_revision=self.improvement.revision
        )
        client = Mock()
        client.call_tool.return_value = ToolResult(
            is_error=False, structured={"repo": REPO, "number": 42, "url": "x"}
        )
        self.approve(approval, client)
        self.assertEqual(improvement_issues.state(self.improvement)["issue"]["ref"], f"{REPO}#42")

    def open_pull(self, number=5):
        improvement_tracking.link_pull(self.improvement, str(number), user=self.user)
        self.improvement.tracking.pull_requests.filter(number=number).update(state="open")

    def prepare(self, role="plan", pull=None, **kwargs):
        return improvement_agents.prepare(
            self.improvement.pk,
            user=self.user,
            role=role,
            expected_revision=self.improvement.revision,
            pull=pull,
            **kwargs,
        )

    def test_each_role_is_its_own_category_c_approval_with_the_exact_payload(self):
        self.publish()
        plan = self.prepare("plan")
        self.assertEqual(self.prepare("plan"), plan)
        self.assertEqual(plan.category, "C")
        self.assertEqual(plan.skill, "improvement-agent-plan")
        self.assertEqual(plan.run_urn, str(self.improvement.urn))
        self.assertEqual(
            plan.actions,
            [
                {
                    "name": "dispatch_agent",
                    "tool": "dispatch_agent",
                    "connection": "github-actions",
                    "arguments": {"repo": REPO, "role": "plan", "issue": 42, "pull": 0},
                    "target_args": ["repo", "role", "issue", "pull"],
                }
            ],
        )
        client = Mock()
        client.call_tool.return_value = run_result("plan")
        self.approve(plan, client)
        self.approve(plan, client)
        client.call_tool.assert_called_once_with(
            "dispatch_agent", {"repo": REPO, "role": "plan", "issue": 42, "pull": 0}
        )
        stage = improvement_agents.state(self.improvement, "plan")
        self.assertEqual(stage["status"], "dispatched")
        self.assertEqual(
            stage["run"], {"id": 4711, "url": f"https://github.com/{REPO}/actions/runs/4711"}
        )
        detail = self.client.get(reverse("web:improvement", args=[self.improvement.pk]))
        self.assertContains(detail, f"https://github.com/{REPO}/actions/runs/4711")
        with self.assertRaisesRegex(improvement_agents.AgentError, "blocked"):
            self.prepare("plan")
        # Another role is another lineage: a plan does not block the implementation.
        implement = self.prepare("implement", pull=99)
        self.assertEqual(implement.skill, "improvement-agent-implement")
        self.assertEqual(implement.actions[0]["arguments"]["pull"], 0)
        self.assertEqual(implement.actions[0]["arguments"]["role"], "implement")

    def test_review_needs_an_open_linked_pull_request_and_is_one_stage_per_pull(self):
        self.publish()
        with self.assertRaisesRegex(improvement_agents.AgentError, "pull"):
            self.prepare("review")
        with self.assertRaisesRegex(improvement_agents.AgentError, "pull"):
            self.prepare("review", pull=5)  # not linked
        improvement_tracking.link_pull(self.improvement, "5", user=self.user)
        with self.assertRaisesRegex(improvement_agents.AgentError, "pull"):
            self.prepare("review", pull=5)  # not read yet / not open
        for state in ("draft", "merged", "closed"):
            self.improvement.tracking.pull_requests.filter(number=5).update(state=state)
            with self.assertRaisesRegex(improvement_agents.AgentError, "pull"):
                self.prepare("review", pull=5)
        self.improvement.tracking.pull_requests.filter(number=5).update(state="open")
        review = self.prepare("review", pull=5)
        self.assertEqual(review.skill, "improvement-agent-review")
        self.assertEqual(review.run_urn, f"{self.improvement.urn}:pull:5")
        self.assertEqual(
            review.actions[0]["arguments"], {"repo": REPO, "role": "review", "issue": 42, "pull": 5}
        )
        self.assertEqual(improvement_agents.owner_of(review), self.improvement)
        client = Mock()
        client.call_tool.return_value = run_result("review", pull=5, run_id=99)
        self.approve(review, client)
        self.assertEqual(improvement_agents.state(self.improvement, "review", 5)["run"]["id"], 99)
        with self.assertRaisesRegex(improvement_agents.AgentError, "blocked"):
            self.prepare("review", pull=5)
        self.open_pull(6)
        self.assertNotEqual(self.prepare("review", pull=6).pk, review.pk)

    def test_configuration_and_state_checks(self):
        with self.assertRaisesRegex(improvement_agents.AgentError, "unpublished"):
            self.prepare("plan")
        self.publish()
        with self.assertRaisesRegex(improvement_agents.AgentError, "role"):
            self.prepare("ship")
        with self.assertRaisesRegex(improvement_agents.AgentError, "stale"):
            improvement_agents.prepare(
                self.improvement.pk, user=self.user, role="plan", expected_revision=99
            )
        with self.settings(JEEVES_IMPROVEMENT_GITHUB_REPO="gdsanger/Other"):
            with self.assertRaisesRegex(improvement_agents.AgentError, "repo"):
                self.prepare("plan")
        self.actions.config = {"repo": "gdsanger/Other"}
        self.actions.save(update_fields=["config"])
        with self.assertRaisesRegex(improvement_agents.AgentError, "connection"):
            self.prepare("plan")
        self.assertEqual(improvement_agents.setup_state(REPO), (None, "missing"))
        response = self.client.post(
            reverse("web:improvement_agent", args=[self.improvement.pk]),
            {"revision": self.improvement.revision, "role": "plan"},
            follow=True,
        )
        self.assertContains(response, "Actions: Read")
        self.assertContains(response, reverse("web:connections"))
        self.actions.config = {"repo": REPO}
        self.actions.save(update_fields=["config"])
        for classification in (Tool.Classification.READ, Tool.Classification.UNCLASSIFIED):
            self.tool.classification = classification
            self.tool.save(update_fields=["classification"])
            with self.assertRaisesRegex(improvement_agents.AgentError, "connection"):
                self.prepare("plan")
        self.assertFalse(Proposal.objects.filter(skill__startswith="improvement-agent").exists())

    def test_owner_isolation(self):
        self.publish()
        plan = self.prepare("plan")
        with self.assertRaisesRegex(improvement_agents.AgentError, "unknown"):
            improvement_agents.prepare(
                self.improvement.pk,
                user=self.other,
                role="plan",
                expected_revision=self.improvement.revision,
            )
        stranger = Client()
        stranger.force_login(self.other)
        response = stranger.post(
            reverse("web:improvement_agent", args=[self.improvement.pk]),
            {"revision": self.improvement.revision, "role": "implement"},
        )
        self.assertEqual(response.status_code, 404)
        for name, pk in (("web:improvement", self.improvement.pk), ("web:proposal", plan.pk)):
            self.assertEqual(stranger.get(reverse(name, args=[pk])).status_code, 404)
        client = Mock()
        self.approve(plan, client, as_client=stranger)
        client.call_tool.assert_not_called()
        plan.refresh_from_db()
        self.assertEqual(plan.status, Proposal.Status.PENDING)
        self.assertEqual(Proposal.objects.filter(skill="improvement-agent-implement").count(), 0)
        # A forged lineage of another person is not resolved to the improvement.
        plan.on_behalf_of = self.other
        self.assertIsNone(improvement_agents.owner_of(plan))

    def test_an_ambiguous_end_blocks_a_second_dispatch(self):
        self.publish()
        plan = self.prepare("plan")
        client = Mock()
        client.call_tool.return_value = ToolResult(
            is_error=True, structured={"error": "unreachable"}
        )
        self.approve(plan, client)
        self.assertEqual(improvement_agents.state(self.improvement, "plan")["status"], "uncertain")
        with self.assertRaisesRegex(improvement_agents.AgentError, "blocked"):
            self.prepare("plan")
        client.call_tool.assert_called_once()
        response = self.client.get(reverse("web:improvement", args=[self.improvement.pk]))
        self.assertContains(response, "Prüfe die Actions im Repository")

    def test_a_result_without_a_verified_run_id_is_not_a_linked_run(self):
        self.publish()
        # Every review is its own stage, so each case gets a pull request of its own.
        for pull, run_id in enumerate((0, -1, True, "7", None), start=11):
            with self.subTest(run_id=run_id):
                self.open_pull(pull)
                review = self.prepare("review", pull=pull)
                client = Mock()
                result = run_result("review", pull=pull)
                result.structured["run_id"] = run_id
                client.call_tool.return_value = result
                self.approve(review, client)
                stage = improvement_agents.state(self.improvement, "review", pull)
                self.assertEqual(stage["status"], "uncertain")
                self.assertIsNone(stage["run"])
        # A result for another stage is not accepted either.
        plan = self.prepare("plan")
        client = Mock()
        client.call_tool.return_value = run_result("review", pull=0)
        self.approve(plan, client)
        self.assertEqual(improvement_agents.state(self.improvement, "plan")["status"], "uncertain")

    def test_a_refusal_before_sending_may_be_prepared_again_but_not_reproposed(self):
        self.publish()
        plan = self.prepare("plan")
        self.actions.daily_write_limit = 0
        self.actions.save(update_fields=["daily_write_limit"])
        client = Mock()
        self.approve(plan, client)
        self.assertEqual(plan.executions.get().status, ActionExecution.Status.REFUSED)
        self.assertEqual(improvement_agents.state(self.improvement, "plan")["status"], "ready")
        page = self.client.get(reverse("web:proposal", args=[plan.pk]))
        self.assertNotContains(page, reverse("web:proposal_repropose", args=[plan.pk]))
        response = self.client.post(reverse("web:proposal_repropose", args=[plan.pk]))
        self.assertRedirects(response, reverse("web:improvement", args=[self.improvement.pk]))
        self.assertEqual(Proposal.objects.filter(skill="improvement-agent-plan").count(), 1)
        fresh = self.prepare("plan")
        self.assertNotEqual(fresh.pk, plan.pk)
        self.assertEqual(fresh.status, Proposal.Status.PENDING)
        client.call_tool.assert_not_called()

    def test_the_approval_preview_shows_arguments_and_cannot_be_corrected(self):
        self.publish()
        self.open_pull(5)
        review = self.prepare("review", pull=5)
        page = self.client.get(reverse("web:proposal", args=[review.pk]))
        self.assertContains(page, REPO)
        self.assertContains(page, f"https://github.com/{REPO}/issues/42")
        self.assertContains(page, f"https://github.com/{REPO}/pull/5")
        self.assertContains(page, reverse("web:improvement", args=[self.improvement.pk]))
        self.assertNotContains(page, reverse("web:proposal_correct", args=[review.pk]))
        forged = '{"repo":"evil/Repo","role":"plan","issue":1,"pull":0}'
        self.client.post(
            reverse("web:proposal_correct", args=[review.pk]),
            {"action_index": 0, "arguments": forged},
        )
        review.refresh_from_db()
        self.assertEqual(
            review.actions[0]["arguments"], {"repo": REPO, "role": "review", "issue": 42, "pull": 5}
        )

    def test_the_view_needs_post_and_a_csrf_token(self):
        self.publish()
        url = reverse("web:improvement_agent", args=[self.improvement.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        data = {"revision": self.improvement.revision, "role": "implement"}
        self.assertEqual(strict.post(url, data).status_code, 403)
        self.assertEqual(Proposal.objects.filter(skill="improvement-agent-implement").count(), 0)
        response = self.client.post(url, {"revision": self.improvement.revision, "role": "ship"})
        self.assertRedirects(response, reverse("web:improvement", args=[self.improvement.pk]))
        self.assertFalse(Proposal.objects.filter(skill__startswith="improvement-agent").exists())

    def start(self, client, role="implement", pull=0):
        with patch("jeeves.connections.tools.client_for", return_value=client):
            return self.client.post(
                reverse("web:improvement_agent", args=[self.improvement.pk]),
                {"revision": self.improvement.revision, "role": role, "pull": pull},
                follow=True,
            )

    def test_one_click_starts_the_implementation(self):
        """ADR 0139: the click prepares and approves the stage; it is dispatched once."""
        self.publish()
        page = self.client.get(reverse("web:improvement", args=[self.improvement.pk]))
        self.assertContains(page, "Umsetzen lassen")
        self.assertNotContains(page, "Plan (einzeln)")
        client = Mock()
        client.call_tool.return_value = run_result("implement")
        response = self.start(client)
        client.call_tool.assert_called_once_with(
            "dispatch_agent", {"repo": REPO, "role": "implement", "issue": 42, "pull": 0}
        )
        self.assertRedirects(
            response, reverse("web:improvement", args=[self.improvement.pk]) + "#agenten"
        )
        self.assertContains(response, "Agent gestartet")
        approval = Proposal.objects.get(skill="improvement-agent-implement")
        self.assertEqual(approval.category, "C")
        self.assertEqual(approval.status, Proposal.Status.EXECUTED)
        self.assertEqual(approval.decided_by, self.user)
        self.assertEqual(
            improvement_agents.state(self.improvement, "implement")["status"], "dispatched"
        )
        # A second click dispatches nothing.
        response = self.start(client)
        client.call_tool.assert_called_once()
        self.assertContains(response, "schon ausgelöst")
        self.assertEqual(Proposal.objects.filter(skill="improvement-agent-implement").count(), 1)

    def test_one_click_approves_a_pending_stage_and_reports_a_refusal(self):
        self.publish()
        pending = self.prepare("implement")
        self.actions.daily_write_limit = 0
        self.actions.save(update_fields=["daily_write_limit"])
        client = Mock()
        response = self.start(client)
        client.call_tool.assert_not_called()
        pending.refresh_from_db()
        self.assertEqual(pending.decided_by, self.user)
        self.assertEqual(pending.executions.get().status, ActionExecution.Status.REFUSED)
        self.assertContains(response, "nicht gestartet")
        self.assertContains(response, reverse("web:proposal", args=[pending.pk]))

    def test_an_earlier_separate_plan_stays_visible(self):
        self.publish()
        plan = self.prepare("plan")
        overview = improvement_agents.overview(self.improvement)
        self.assertEqual([s["role"] for s in overview["stages"]], ["plan", "implement"])
        self.assertEqual(overview["stages"][0]["approval"], plan)

    def test_one_click_review_of_an_unlinked_pull_is_refused(self):
        self.publish()
        client = Mock()
        response = self.start(client, role="review", pull=5)
        client.call_tool.assert_not_called()
        self.assertContains(response, "offenen Pull Request")
