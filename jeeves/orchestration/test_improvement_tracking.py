from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.audit.models import AuditEntry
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


class TrackingBase(TestCase):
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


class ImprovementTrackingTests(TrackingBase):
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

    def merged_client(self, merge_sha, compare=None):
        client = self.client_for_sync()
        client.pull_request.return_value.update(
            state="closed", merged=True, merge_commit_sha=merge_sha
        )
        client.compare = Mock(return_value=compare)
        if compare is None:
            client.compare.side_effect = GitHubError("down", reason="unreachable")
        return client

    def marker(self, sha, revision=None):
        import tempfile
        from pathlib import Path

        from django.test import override_settings

        folder = tempfile.mkdtemp()
        (Path(folder) / "rollout-confirmed").write_text(f"{sha}\n")
        override = override_settings(
            JEEVES_DEPLOY_STATE_DIR=folder, JEEVES_REVISION=revision or sha[:12]
        )
        override.enable()
        self.addCleanup(override.disable)
        return Path(folder) / "rollout-confirmed"

    def test_deployment_evidence_from_compare_and_live_marker(self):
        merge, deployed = "a" * 40, "b" * 40
        marker = self.marker(deployed)
        pull = tracking.link_pull(self.proposal, "54", user=self.user)
        client = self.merged_client(
            merge,
            {
                "base_commit": {"sha": merge},
                "merge_base_commit": {"sha": merge},
                "status": "ahead",
            },
        )
        tracking.sync(client_factory=lambda _: client)
        client.compare.assert_called_once_with(REPO, merge, deployed)
        detail = reverse("web:improvement", args=[self.proposal.pk])
        self.client.force_login(self.user)
        self.assertContains(self.client.get(detail), "Auf dieser Instanz ausgerollt")
        # Page view makes no GitHub call; a replaced marker removes the evidence at once.
        marker.write_text("c" * 40 + "\n")
        self.assertContains(self.client.get(detail), "Deployment nicht bestätigt")
        marker.write_text("not a sha")
        self.assertContains(self.client.get(detail), "Deployment nicht bestätigt")
        marker.unlink()
        self.assertContains(self.client.get(detail), "Deployment nicht bestätigt")
        client.compare.assert_called_once()
        pull.refresh_from_db()
        self.assertTrue(pull.deploy_included)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, "approved")

        next_revision = "c" * 40
        marker.write_text(next_revision + "\n")
        unavailable = self.merged_client(merge)
        later = timezone.now() + timedelta(hours=2)
        with (
            self.settings(JEEVES_REVISION=next_revision[:12]),
            patch("django.utils.timezone.now", return_value=later),
        ):
            tracking.sync(client_factory=lambda _: unavailable)
            unavailable.compare.assert_called_once_with(REPO, merge, next_revision)
            self.assertContains(self.client.get(detail), "Deployment nicht bestätigt")
            self.assertNotContains(self.client.get(detail), "Auf dieser Instanz ausgerollt")

    def test_known_pair_is_not_compared_again_and_absence_is_distinct(self):
        merge, deployed = "a" * 40, "b" * 40
        self.marker(deployed)
        tracking.link_pull(self.proposal, "54", user=self.user)
        client = self.merged_client(
            merge,
            {
                "base_commit": {"sha": merge},
                "merge_base_commit": {"sha": deployed},
                "status": "behind",
            },
        )
        tracking.sync(client_factory=lambda _: client)
        later = timezone.now() + timedelta(hours=2)
        with patch("django.utils.timezone.now", return_value=later):
            tracking.sync(client_factory=lambda _: client)
        client.compare.assert_called_once()
        pull = ImprovementPullRequest.objects.get()
        self.assertIs(pull.deploy_included, False)
        overview = tracking.overview(self.proposal)
        self.assertEqual(overview["pulls"][0]["deployment"], "absent")

    def test_open_pull_test_merge_sha_and_failed_compare_stay_unconfirmed(self):
        self.marker("b" * 40)
        tracking.link_pull(self.proposal, "54", user=self.user)
        client = self.client_for_sync()
        client.pull_request.return_value["merge_commit_sha"] = "a" * 40
        client.compare = Mock()
        tracking.sync(client_factory=lambda _: client)
        client.compare.assert_not_called()
        self.assertEqual(ImprovementPullRequest.objects.get().merge_sha, "")
        failing = self.merged_client("a" * 40)
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(hours=2)):
            tracking.sync(client_factory=lambda _: failing)
        overview = tracking.overview(self.proposal)
        self.assertEqual(overview["pulls"][0]["deployment"], "unconfirmed")

    def test_exact_match_needs_no_request_and_compare_rejects_bad_input(self):
        merge = "d" * 40
        self.marker(merge)
        tracking.link_pull(self.proposal, "54", user=self.user)
        client = self.merged_client(merge)
        tracking.sync(client_factory=lambda _: client)
        client.compare.assert_not_called()
        self.assertEqual(tracking.overview(self.proposal)["pulls"][0]["deployment"], "deployed")
        requests = []

        def response(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={"base_commit": {"sha": merge}})

        with httpx.Client(transport=httpx.MockTransport(response)) as http:
            with patch.object(Connection, "get_secret", return_value="t"):
                gh = GitHubClient(self.connection, http=http)
                for base, head in ((merge, "abc"), ("../x", merge), (merge, "E" * 40)):
                    with self.assertRaises(GitHubError):
                        gh.compare(REPO, base, head)
                self.assertEqual(requests, [])
                gh.compare(REPO, merge, "e" * 40)
                with self.assertRaises(GitHubError):
                    gh.compare(REPO, "f" * 40, "e" * 40)
        self.assertEqual(requests[0], f"/repos/{REPO}/compare/{merge}...{'e' * 40}")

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


class AgentPullDiscoveryTests(TrackingBase):
    """ADR 0139: the draft PR of the implementation workflow is linked by its fixed branch."""

    def started(self):
        Proposal.objects.create(
            skill=tracking.AGENT_SKILL,
            run_urn=str(self.proposal.urn),
            category="C",
            status=Proposal.Status.EXECUTED,
            on_behalf_of=self.user,
            actions=[{"tool": "dispatch_agent", "arguments": {"repo": REPO}}],
        )

    @staticmethod
    def pull(number, *, ref="jeeves/issue-42", head=REPO, base=REPO):
        return {
            "number": number,
            "head": {"ref": ref, "repo": {"full_name": head}},
            "base": {"ref": "main", "repo": {"full_name": base}},
        }

    def test_nothing_is_looked_up_before_an_implementation_was_started(self):
        client = self.client_for_sync()
        tracking.sync(client_factory=lambda _: client)
        client.pulls_from_branch.assert_not_called()
        self.assertFalse(ImprovementPullRequest.objects.exists())

    def test_only_the_agent_branch_of_the_same_repository_is_linked_once(self):
        self.started()
        client = self.client_for_sync()
        client.pulls_from_branch.return_value = [
            self.pull(60),
            self.pull(61, ref="jeeves/issue-420"),
            self.pull(62, head="stranger/Jeeves"),
            self.pull(63, base="gdsanger/Other"),
            self.pull("64"),
            self.pull(42),
            "junk",
        ]
        tracking.sync(client_factory=lambda _: client)
        client.pulls_from_branch.assert_called_once_with(REPO, "jeeves/issue-42")
        self.assertEqual(
            list(ImprovementPullRequest.objects.values_list("number", flat=True)), [60]
        )
        linked = AuditEntry.objects.get(action="orchestration.improvement_pull_linked")
        self.assertEqual((linked.actor_type, linked.on_behalf_of), ("jeeves", self.user))
        # A person who unlinks it keeps it unlinked.
        tracking.unlink_pull(self.proposal, 60, user=self.user)
        later = timezone.now() + timedelta(minutes=16)
        with patch("django.utils.timezone.now", return_value=later):
            tracking.sync(client_factory=lambda _: client)
        self.assertFalse(ImprovementPullRequest.objects.exists())

    def test_a_failed_lookup_keeps_the_issue_reading(self):
        self.started()
        client = self.client_for_sync()
        client.pulls_from_branch.side_effect = GitHubError("down", reason="unreachable")
        tracking.sync(client_factory=lambda _: client)
        entry = ImprovementTracking.objects.get(improvement=self.proposal)
        self.assertEqual((entry.state, entry.error), ("open", ""))

    def test_the_branch_lookup_is_a_get_on_the_pulls_list(self):
        requests = []

        def response(request):
            requests.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, json=[])

        with httpx.Client(transport=httpx.MockTransport(response)) as http:
            with patch.object(Connection, "get_secret", return_value="token-not-sent"):
                client = GitHubClient(self.connection, http=http)
                self.assertEqual(client.pulls_from_branch(REPO, "jeeves/issue-42"), [])
                for bad in ("../x", "a b", ""):
                    with self.assertRaises(GitHubError):
                        client.pulls_from_branch(REPO, bad)
        self.assertEqual(
            requests,
            [
                (
                    "GET",
                    f"/repos/{REPO}/pulls",
                    {"head": "gdsanger:jeeves/issue-42", "state": "all", "per_page": "10"},
                )
            ],
        )
