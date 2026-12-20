from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.github import GitHubClient, GitHubError
from jeeves.connections.models import Connection
from jeeves.orchestration import improvement_issues
from jeeves.orchestration import improvement_tracking as tracking
from jeeves.orchestration.models import (
    CapabilityGap,
    ImprovementProposal,
    ImprovementPullRequest,
    ImprovementTracking,
)

REPO = "gdsanger/Jeeves"


class ImprovementTrackingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.user = users.objects.create_user(username="christian")
        cls.other = users.objects.create_user(username="other")
        gap = CapabilityGap.objects.create(
            on_behalf_of=cls.user, title="Vertragsfristen", normalized_title="vertragsfristen"
        )
        cls.proposal = ImprovementProposal.objects.create(
            gap=gap,
            on_behalf_of=cls.user,
            title=gap.title,
            brief="Fristen anzeigen",
            status="approved",
        )
        cls.approval = Proposal.objects.create(
            skill=improvement_issues.SKILL,
            run_urn=str(cls.proposal.urn),
            category="C",
            status=Proposal.Status.EXECUTED,
            on_behalf_of=cls.user,
            actions=[{"tool": "create_issue", "arguments": {"repo": REPO}}],
        )
        ActionExecution.objects.create(
            proposal=cls.approval,
            index=0,
            name="create_issue",
            status=ActionExecution.Status.OK,
            output={"repo": REPO, "number": 42},
        )
        cls.connection = Connection.objects.create(
            name="Read",
            slug="github",
            kind=Connection.Kind.GITHUB,
            secret_encrypted="tests-replace-the-client",
            config={"repos": [REPO]},
        )

    def client_for_sync(self):
        client = Mock()
        client.issue.return_value = {"number": 42, "state": "open", "assignees": [{"login": "dev"}]}
        client.pull_request.return_value = {
            "number": 54,
            "state": "open",
            "draft": True,
            "title": "Fristen",
            "base": {"repo": {"full_name": REPO}},
        }
        return client

    def test_worker_discovers_existing_issue_and_reads_assignment(self):
        client = self.client_for_sync()
        factory = Mock(return_value=client)
        tracking.sync(client_factory=factory)
        entry = ImprovementTracking.objects.get(improvement=self.proposal)
        self.assertEqual(
            (entry.repo, entry.number, entry.state, entry.assignees), (REPO, 42, "open", ["dev"])
        )
        self.assertIsNotNone(entry.checked_at)
        factory.assert_called_once_with(self.connection)
        client.issue.assert_called_once_with(REPO, 42)
        client.pull_request.assert_not_called()

    def test_pull_status_transitions_and_last_known_issue_state_survives_failure(self):
        pull = tracking.link_pull(
            self.proposal, f"https://github.com/{REPO}/pull/54", user=self.user
        )
        self.assertEqual(tracking.link_pull(self.proposal, "54", user=self.user), pull)
        client = self.client_for_sync()
        tracking.sync(client_factory=lambda _: client)
        pull.refresh_from_db()
        self.assertEqual(pull.state, "draft")
        original = ImprovementTracking.objects.get(pk=pull.tracking_id)
        now = timezone.now() + timedelta(minutes=16)
        client.issue.side_effect = GitHubError("temporary", reason="unreachable")
        client.pull_request.return_value.update(state="closed", draft=False, merged=True)
        with patch("django.utils.timezone.now", return_value=now):
            tracking.sync(client_factory=lambda _: client)
        pull.refresh_from_db()
        self.assertEqual(pull.state, "merged")
        updated = ImprovementTracking.objects.get(pk=pull.tracking_id)
        self.assertEqual(updated.checked_at, original.checked_at)
        self.assertEqual((updated.state, updated.error), ("open", "unreachable"))

    def test_ownership_and_same_repository_on_link_and_unlink(self):
        self.client.force_login(self.other)
        url = reverse("web:improvement_pull_link", args=[self.proposal.pk])
        self.assertEqual(self.client.post(url, {"pull": "54"}).status_code, 404)
        self.client.force_login(self.user)
        for value in (
            "https://github.com/other/Jeeves/pull/54",
            "42",
            "https://example.net/pull/54",
        ):
            with self.subTest(value=value), self.assertRaises(tracking.TrackingError):
                tracking.link_pull(self.proposal, value, user=self.user)
        self.client.post(url, {"pull": "54"})
        pull = ImprovementPullRequest.objects.get()
        self.assertEqual(pull.number, 54)
        detail = reverse("web:improvement", args=[self.proposal.pk])
        self.assertContains(self.client.get(detail), f"https://github.com/{REPO}/pull/54")
        unlink = reverse("web:improvement_pull_unlink", args=[self.proposal.pk, pull.number])
        self.assertEqual(self.client.get(unlink).status_code, 405)
        self.assertRedirects(self.client.post(unlink), detail)
        self.assertFalse(ImprovementPullRequest.objects.exists())

    def test_rest_calls_remain_get_only_and_fixed_to_the_requested_record(self):
        requests = []

        def response(request):
            requests.append((request.method, request.url.path))
            return httpx.Response(200, json={"number": 54})

        with httpx.Client(transport=httpx.MockTransport(response)) as http:
            with patch.object(Connection, "get_secret", return_value="token-not-sent"):
                client = GitHubClient(self.connection, http=http)
                self.assertEqual(client.pull_request(REPO, 54), {"number": 54})
                with self.assertRaises(GitHubError):
                    client.issue(REPO, 42)  # unexpectedly returned a different record
                with self.assertRaises(GitHubError):
                    client.pull_request("https://wrong.example/repo", 54)
        self.assertEqual(
            requests, [("GET", f"/repos/{REPO}/pulls/54"), ("GET", f"/repos/{REPO}/issues/42")]
        )
