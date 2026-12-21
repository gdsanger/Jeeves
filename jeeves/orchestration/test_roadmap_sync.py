import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.github import GitHubClient, GitHubError
from jeeves.connections.models import Connection
from jeeves.core.crypto import SecretUnreadable
from jeeves.orchestration import (
    improvement_issues,
    improvement_tracking,
    improvements,
    roadmap_sync,
)
from jeeves.orchestration.models import (
    CapabilityGap,
    ImprovementProposal,
    ImprovementPullRequest,
    ImprovementTracking,
    ImprovementVerificationPlan,
)

REPO = "gdsanger/Jeeves"
SHA = "a" * 40
ROADMAP = """# Jeeves roadmap

| Done | ID | Deliverable | Priority | Effort | Requires |
| --- | --- | --- | --- | --- | --- |
| [x] | J24 | Publish approved proposals | P1 | M | J23 |
| [ ] | J27 | Verify improvements | P2 | L | J25 |
| [ ] | J28 | Keep the roadmap current | P2 | M | J23 |
| [ ] | J29 | Duplicated row | P2 | M | — |
| [ ] | J29 | Duplicated row again | P2 | M | — |

## M5

### J27 · Verify improvements after deployment

**Issue brief** · Check it.

### J28 · Keep the roadmap current from development evidence

**Issue brief** · Reduce manual status upkeep.

**Accept when** nothing completes without evidence.

## Original delivery sequence

This sequence records the original rollout plan.
"""
UNMANAGED = f"| J30 | [#7]({'https://github.com/' + REPO}/issues/7) open | — | — |"


class FakeClient:
    def __init__(self, text):
        self.text = text
        self.error = None
        self.private = False
        self.calls = []

    def file_text(self, repo, path, *, ref, max_bytes=0):
        self.calls.append((repo, path, ref))
        if self.error:
            raise self.error
        return self.text

    def repository(self, repo):
        return {"full_name": repo, "private": self.private}


@override_settings(JEEVES_IMPROVEMENT_GITHUB_REPO=REPO)
class RoadmapBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.user = users.objects.create_user(username="christian")
        cls.other = users.objects.create_user(username="other")
        cls.connection = Connection.objects.create(
            name="Read",
            slug="github",
            kind=Connection.Kind.GITHUB,
            secret_encrypted="tests-replace-the-client",
            config={"repos": [REPO]},
        )

    def setUp(self):
        self.revision = patch.object(improvement_tracking, "confirmed_revision", return_value=None)
        self.revision_mock = self.revision.start()
        self.addCleanup(self.revision.stop)
        self.fake = FakeClient(ROADMAP)
        self.count = 0

    def improvement(
        self,
        *,
        user=None,
        roadmap_id="J28",
        number=42,
        repo=REPO,
        status="approved",
        published=True,
        tracked=True,
        title="Vertragsfristen privat",
    ):
        user = user or self.user
        self.count += 1
        gap = CapabilityGap.objects.create(
            on_behalf_of=user, title=f"{title} {self.count}", normalized_title=f"gap-{self.count}"
        )
        proposal = ImprovementProposal.objects.create(
            gap=gap,
            on_behalf_of=user,
            title=gap.title,
            brief="Geheimer Fall",
            status=status,
            roadmap_id=roadmap_id,
        )
        if published:
            approval = Proposal.objects.create(
                skill=improvement_issues.SKILL,
                run_urn=str(proposal.urn),
                category="C",
                status=Proposal.Status.EXECUTED,
                on_behalf_of=user,
                actions=[{"tool": "create_issue", "arguments": {"repo": repo}}],
            )
            ActionExecution.objects.create(
                proposal=approval,
                index=0,
                name="create_issue",
                status=ActionExecution.Status.OK,
                output={"repo": repo, "number": number},
            )
        if published and tracked:
            now = timezone.now()
            ImprovementTracking.objects.create(
                improvement=proposal,
                repo=repo,
                number=number,
                state="open",
                checked_at=now,
                attempted_at=now - timedelta(minutes=1),
            )
        return proposal

    def pull(self, proposal, number=54, state="merged", sha=SHA, error=""):
        now = timezone.now()
        return ImprovementPullRequest.objects.create(
            tracking=proposal.tracking,
            number=number,
            state=state,
            merge_sha=sha if state == "merged" else "",
            checked_at=now,
            attempted_at=now - timedelta(minutes=1),
            error=error,
        )

    def reconcile(self, user=None):
        return roadmap_sync.reconcile(user or self.user, client_factory=lambda _: self.fake)

    def git_apply(self, text, patch_text):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "docs", "roadmap.md")
            target.parent.mkdir()
            target.write_text(text, encoding="utf-8", newline="")
            Path(folder, "roadmap.patch").write_bytes(patch_text.encode())
            for args in (["--check"], []):
                subprocess.run(
                    ["git", "apply", *args, "roadmap.patch"], cwd=folder, check=True, timeout=30
                )
            return target.read_text(encoding="utf-8")

    @staticmethod
    def backlog(text):
        return [line for line in text.split("\n") if line.startswith("| [")]

    def codes(self, result):
        return {finding["roadmap_id"]: finding["code"] for finding in result.issues}


class ReconcileTests(RoadmapBase):
    def test_patch_is_deterministic_applies_and_is_idempotent(self):
        proposal = self.improvement()
        self.pull(proposal)
        first, second = self.reconcile(), self.reconcile()
        self.assertEqual(first.patch, second.patch)
        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(self.fake.calls[0], (REPO, "docs/roadmap.md", "main"))
        applied = self.git_apply(ROADMAP, first.patch)
        self.assertIn(roadmap_sync.START, applied)
        self.assertEqual(applied.count("| J28 |"), 2)  # backlog row and evidence row
        self.fake.text = applied
        again = self.reconcile()
        self.assertTrue(again.empty)
        self.assertEqual(again.patch, "")

    def test_only_static_labels_and_validated_links_are_added(self):
        proposal = self.improvement()
        self.pull(proposal)
        self.pull(proposal, number=55, state="draft")
        patch_text = self.reconcile().patch
        added = [
            line[1:]
            for line in patch_text.splitlines()
            if line.startswith("+") and not line.startswith("+++") and line[1:]
        ]
        issue = f"[#42](https://github.com/{REPO}/issues/42) open"
        pulls = (
            f"[#54](https://github.com/{REPO}/pull/54) merged, "
            f"[#55](https://github.com/{REPO}/pull/55) draft"
        )
        self.assertEqual(
            added,
            [
                roadmap_sync.HEADING,
                roadmap_sync.NOTE,
                roadmap_sync.START,
                roadmap_sync.TABLE_HEAD,
                roadmap_sync.TABLE_SEP,
                f"| J28 | {issue} | {pulls} | — |",
                roadmap_sync.END,
            ],
        )
        for private in ("privat", "Geheimer", "christian"):
            self.assertNotIn(private, patch_text)

    def test_backlog_is_never_touched_and_completion_stays_unchanged(self):
        proposal = self.improvement()
        self.pull(proposal)
        self.revision_mock.return_value = SHA
        applied = self.git_apply(ROADMAP, self.reconcile().patch)
        self.assertEqual(self.backlog(applied), self.backlog(ROADMAP))
        self.assertIn("| [ ] | J28 |", applied)
        removed = [
            line
            for line in self.reconcile().patch.splitlines()
            if line.startswith("-") and not line.startswith("---")
        ]
        self.assertEqual(removed, [])

    def test_merged_pull_and_deployment_are_separate_observations(self):
        proposal = self.improvement()
        self.pull(proposal)
        row = next(
            line for line in self.reconcile().patch.splitlines() if line.startswith("+| J28")
        )
        self.assertTrue(row.endswith("merged | — |"))
        self.revision_mock.return_value = SHA
        row = next(
            line for line in self.reconcile().patch.splitlines() if line.startswith("+| J28")
        )
        self.assertIn("merged | [aaaaaaa](https://github.com/gdsanger/Jeeves/commit/" + SHA, row)
        self.assertTrue(row.endswith("(#54) |"))

    def test_plan_alone_and_open_issue_generate_no_completion(self):
        proposal = self.improvement()
        ImprovementVerificationPlan.objects.create(
            improvement=proposal,
            expected_outcome="Fristen sind sichtbar",
            verification_check="Prüfen",
            baseline="0",
            observation_window="14 Tage",
        )
        applied = self.git_apply(ROADMAP, self.reconcile().patch)
        self.assertIn("| [ ] | J28 |", applied)
        self.assertIn("| — | — |", applied)

    def test_closed_issue_does_not_complete_item_and_cached_rollout_is_used(self):
        proposal = self.improvement()
        pull = self.pull(proposal)
        ImprovementTracking.objects.filter(pk=proposal.tracking.pk).update(state="closed")
        revision = "b" * 40
        self.revision_mock.return_value = revision
        for included in (True, False):
            with self.subTest(included=included):
                ImprovementPullRequest.objects.filter(pk=pull.pk).update(
                    deploy_merge_sha=SHA,
                    deploy_revision_sha=revision,
                    deploy_included=included,
                    deploy_compared_at=timezone.now(),
                )
                result = self.reconcile()
                applied = self.git_apply(ROADMAP, result.patch)
                self.assertIn("| [ ] | J28 |", applied)
                self.assertIn("/issues/42) closed", applied)
                self.assertEqual(f"/commit/{SHA}" in applied, included)
                evidence = result.changes[0]["row"].pulls[0]
                self.assertEqual(evidence.rollout_revision, revision)

    def test_duplicate_after_a_row_without_trailing_pipe_is_ambiguous(self):
        self.improvement()
        self.fake.text = ROADMAP.replace(
            "| [ ] | J28 | Keep the roadmap current | P2 | M | J23 |\n",
            "| [ ] | J28 | Keep the roadmap current | P2 | M | J23\n"
            "| [ ] | J28 | Duplicate | P2 | M | J23 |\n",
        )
        result = self.reconcile()
        self.assertTrue(result.empty)
        self.assertEqual(self.codes(result), {"J28": "ambiguous_id"})

    def test_fenced_example_is_preserved_and_real_table_is_added(self):
        self.improvement()
        example = "\n".join(
            [
                "```markdown",
                roadmap_sync.START,
                roadmap_sync.TABLE_HEAD,
                roadmap_sync.TABLE_SEP,
                UNMANAGED,
                roadmap_sync.END,
                "```",
                "",
            ]
        )
        before = ROADMAP + "\n" + example
        self.fake.text = before
        updated = self.git_apply(before, self.reconcile().patch)
        self.assertIn(example, updated)
        self.assertEqual(updated.count(roadmap_sync.START), 2)
        self.fake.text = updated
        self.assertTrue(self.reconcile().empty)

    def test_unmatched_mappings_become_findings_without_rows(self):
        cases = {
            "J99": self.improvement(roadmap_id="J99", number=1),  # not in the backlog
            "J29": self.improvement(roadmap_id="J29", number=2),  # twice in the backlog
            "J24": self.improvement(roadmap_id="J24", number=3, published=False),
            "J27": self.improvement(roadmap_id="J27", number=4, repo="other/Jeeves"),
        }
        self.improvement(roadmap_id="", number=5, title="Keep the roadmap current")
        self.improvement(roadmap_id="J28", number=6, status="draft")
        self.improvement(user=self.other, roadmap_id="J28", number=7)
        result = self.reconcile()
        self.assertEqual(len(cases), 4)
        self.assertEqual(
            self.codes(result),
            {
                "J99": "unknown_id",
                "J29": "ambiguous_id",
                "J24": "no_issue",
                "J27": "other_repo",
            },
        )
        self.assertTrue(result.empty)
        self.assertEqual(result.changes, [])

    def test_foreign_user_sees_only_own_mappings(self):
        self.improvement(user=self.other, roadmap_id="J28")
        self.assertTrue(self.reconcile().empty)
        self.assertFalse(self.reconcile(self.other).empty)

    def test_unavailable_tracking_preserves_published_row(self):
        proposal = self.improvement()
        pull = self.pull(proposal)
        applied = self.git_apply(ROADMAP, self.reconcile().patch)
        self.fake.text = applied
        pull.state, pull.error = "closed", "unreachable"
        pull.save()
        result = self.reconcile()
        self.assertTrue(result.empty)
        self.assertEqual(self.codes(result), {"J28": "unavailable"})
        # An in-flight read (attempt newer than the last success) is unavailable as well.
        pull.error = ""
        pull.attempted_at = timezone.now() + timedelta(minutes=5)
        pull.save()
        self.assertEqual(self.codes(self.reconcile()), {"J28": "unavailable"})
        # Healthy rows still change while another one is unavailable.
        self.improvement(roadmap_id="J27", number=9)
        result = self.reconcile()
        self.assertEqual([c["roadmap_id"] for c in result.changes], ["J27"])

    def test_missing_tracking_is_unavailable(self):
        self.improvement(tracked=False)
        result = self.reconcile()
        self.assertEqual(self.codes(result), {"J28": "unavailable"})
        self.assertTrue(result.empty)

    def test_published_deployment_is_not_retracted_by_a_later_rollout(self):
        proposal = self.improvement()
        self.pull(proposal)
        self.revision_mock.return_value = SHA
        applied = self.git_apply(ROADMAP, self.reconcile().patch)
        self.fake.text = applied
        self.revision_mock.return_value = "b" * 40  # newer rollout, nothing compared yet
        self.assertTrue(self.reconcile().empty)

    def test_updates_only_managed_rows_and_keeps_unmanaged_evidence(self):
        proposal = self.improvement()
        section = [
            roadmap_sync.START,
            roadmap_sync.TABLE_HEAD,
            roadmap_sync.TABLE_SEP,
            UNMANAGED,
            roadmap_sync.END,
        ]
        text = ROADMAP.replace(
            "\n## Original delivery sequence", "\n" + "\n".join(section) + "\n\n## Original"
        )
        self.fake.text = text
        applied = self.git_apply(text, self.reconcile().patch)
        lines = applied.split("\n")
        self.assertLess(
            next(i for i, line in enumerate(lines) if line.startswith("| J28 | [#42]")),
            lines.index(UNMANAGED),
        )
        self.assertEqual(applied.count(UNMANAGED), 1)
        self.fake.text = applied
        self.assertTrue(self.reconcile().empty)
        self.pull(proposal)
        update = self.reconcile()
        self.assertEqual(
            [(c["roadmap_id"], c["action"]) for c in update.changes], [("J28", "updated")]
        )
        again = self.git_apply(applied, update.patch)
        self.assertEqual(again.count("| J28 |"), 2)
        self.assertIn(UNMANAGED, again)

    def test_unsafe_upstream_values_never_reach_the_patch(self):
        proposal = self.improvement()
        pull = self.pull(proposal, sha="not-a-sha\n| J01 |")
        pull.title = "<script>"
        pull.save()
        self.revision_mock.return_value = SHA
        patch_text = self.reconcile().patch
        self.assertNotIn("not-a-sha", patch_text)
        self.assertNotIn("script", patch_text)
        self.assertNotIn("| J01 |", patch_text)

    def test_unreadable_inputs_are_recoverable_errors(self):
        for reason, code in (
            ("not_found", "missing"),
            ("unreachable", "unavailable"),
            ("forbidden", "unavailable"),
            ("too_large", "too_large"),
            ("bad_response", "malformed"),
        ):
            self.fake.error = GitHubError("x", reason=reason)
            with self.subTest(reason=reason), self.assertRaises(roadmap_sync.RoadmapError) as ctx:
                self.reconcile()
            self.assertEqual(ctx.exception.code, code)

    def test_malformed_roadmaps_are_rejected(self):
        two_markers = (
            ROADMAP + f"\n{roadmap_sync.START}\n{roadmap_sync.START}\n{roadmap_sync.END}\n"
        )
        broken = ROADMAP + f"\n{roadmap_sync.START}\nnot a table\n{roadmap_sync.END}\n"
        self.improvement()
        for text in (
            "# nothing\n",
            ROADMAP.rstrip("\n"),
            ROADMAP.replace("\n", "\r\n"),
            ROADMAP.replace("### J28 ·", "### J28 -", 1).replace("### J27", "### J28"),
            two_markers,
            broken,
            ROADMAP + ROADMAP,
        ):
            self.fake.text = text
            with self.subTest(text=text[:40]), self.assertRaises(roadmap_sync.RoadmapError) as ctx:
                self.reconcile()
            self.assertEqual(ctx.exception.code, "malformed")

    def test_connection_and_visibility_problems(self):
        self.improvement()
        self.fake.private = True
        with self.assertRaises(roadmap_sync.RoadmapError) as ctx:
            self.reconcile()
        self.assertEqual(ctx.exception.code, "private")
        self.connection.enabled = False
        self.connection.save()
        with self.assertRaises(roadmap_sync.RoadmapError) as ctx:
            self.reconcile()
        self.assertEqual(ctx.exception.code, "config")
        with override_settings(JEEVES_IMPROVEMENT_GITHUB_REPO="nonsense"):
            with self.assertRaises(roadmap_sync.RoadmapError) as ctx:
                self.reconcile()
            self.assertEqual(ctx.exception.code, "config")

    def test_the_real_roadmap_backlog_parses(self):
        text = Path(__file__).resolve().parents[2].joinpath("docs", "roadmap.md").read_text("utf-8")
        counts = roadmap_sync.backlog_ids(roadmap_sync._split(text))
        self.assertEqual(counts["J28"], 1)


class MappingTests(RoadmapBase):
    def map(self, proposal, value, user=None, revision=None):
        proposal.refresh_from_db()
        return improvements.map_roadmap(
            proposal.pk,
            user=user or self.user,
            expected_revision=proposal.revision if revision is None else revision,
            roadmap_id=value,
        )

    def test_assign_clear_and_revision(self):
        proposal = self.improvement(roadmap_id="", published=False)
        before = proposal.revision
        self.assertEqual(self.map(proposal, " J28 ").roadmap_id, "J28")
        proposal.refresh_from_db()
        self.assertEqual(proposal.revision, before + 1)
        self.map(proposal, "J28")  # unchanged: no new revision
        proposal.refresh_from_db()
        self.assertEqual(proposal.revision, before + 1)
        self.map(proposal, "")
        proposal.refresh_from_db()
        self.assertEqual((proposal.roadmap_id, proposal.revision), ("", before + 2))

    def test_validation_stale_state_owner_and_duplicates(self):
        first = self.improvement(roadmap_id="", published=False)
        second = self.improvement(roadmap_id="", published=False)
        for bad in ("j28", "J2", "J288", "K28", "J２８", "28", "J28 J29"):
            with self.subTest(value=bad), self.assertRaises(improvements.ReviewError) as ctx:
                self.map(first, bad)
            self.assertEqual(str(ctx.exception), "invalid")
        with self.assertRaises(improvements.ReviewError) as ctx:
            self.map(first, "J28", revision=first.revision + 5)
        self.assertEqual(str(ctx.exception), "stale")
        self.map(first, "J28")
        with self.assertRaises(improvements.ReviewError) as ctx:
            self.map(second, "J28")
        self.assertEqual(str(ctx.exception), "duplicate")
        with self.assertRaises(improvements.ReviewError) as ctx:
            self.map(first, "J27", user=self.other)
        self.assertEqual(str(ctx.exception), "unknown")
        draft = self.improvement(roadmap_id="", status="draft", published=False)
        with self.assertRaises(improvements.ReviewError) as ctx:
            self.map(draft, "J27")
        self.assertEqual(str(ctx.exception), "state")
        # Another owner may use the same ID, the database refuses a second one for the owner.
        self.map(
            self.improvement(user=self.other, roadmap_id="", published=False), "J28", self.other
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ImprovementProposal.objects.filter(pk=second.pk).update(roadmap_id="J28")

    def test_reopen_clears_the_mapping(self):
        proposal = self.improvement(published=False)
        improvements.review(
            proposal.pk, user=self.user, expected_revision=proposal.revision, action="reopen"
        )
        proposal.refresh_from_db()
        self.assertEqual((proposal.status, proposal.roadmap_id), ("draft", ""))

    def test_web_form(self):
        proposal = self.improvement(roadmap_id="", published=False)
        url = reverse("web:improvement_roadmap_id", args=[proposal.pk])
        self.assertEqual(self.client.post(url, {"revision": 1}).status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.post(url, {"revision": 1, "roadmap_id": "J28"}).status_code, 404
        )
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, {"revision": 1, "roadmap_id": "x"}).status_code, 400)
        detail = reverse("web:improvement", args=[proposal.pk])
        self.assertRedirects(self.client.post(url, {"revision": 1, "roadmap_id": "J28"}), detail)
        proposal.refresh_from_db()
        self.assertEqual(proposal.roadmap_id, "J28")
        stale = self.client.post(url, {"revision": 1, "roadmap_id": "J27"})
        self.assertRedirects(stale, detail)
        self.assertContains(self.client.get(detail), 'value="J28"')
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post(url, {"revision": 2, "roadmap_id": ""}).status_code, 403)


class RoadmapViewTests(RoadmapBase):
    def setUp(self):
        super().setUp()
        patcher = patch.object(roadmap_sync, "GitHubClient", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.proposal = self.improvement()
        self.pull(self.proposal)
        self.client.force_login(self.user)

    def fingerprint(self):
        return self.reconcile().fingerprint

    def test_anonymous_and_csrf(self):
        anonymous = Client()
        for name in ("roadmap_sync", "roadmap_preview", "roadmap_download"):
            self.assertEqual(anonymous.get(reverse(f"web:{name}")).status_code, 302, name)
        self.assertEqual(self.client.get(reverse("web:roadmap_preview")).status_code, 405)
        self.assertEqual(self.client.get(reverse("web:roadmap_download")).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        for name in ("roadmap_preview", "roadmap_download"):
            self.assertEqual(csrf.post(reverse(f"web:{name}")).status_code, 403)

    def test_page_reads_nothing_until_the_person_asks(self):
        self.assertContains(
            self.client.get(reverse("web:roadmap_sync")), "Roadmap jetzt abgleichen"
        )
        self.assertEqual(self.fake.calls, [])

    def test_preview_shows_diff_and_download_returns_the_reviewed_bytes(self):
        preview = self.client.post(reverse("web:roadmap_preview"))
        self.assertContains(preview, "diff --git a/docs/roadmap.md")
        self.assertContains(preview, f"https://github.com/{REPO}/pull/54")
        fingerprint = self.fingerprint()
        response = self.client.post(reverse("web:roadmap_download"), {"fingerprint": fingerprint})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.reconcile().patch.encode())
        self.assertIn("roadmap.patch", response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_any_change_after_preview_forces_a_fresh_review(self):
        url = reverse("web:roadmap_download")
        original = self.fingerprint()
        self.assertEqual(self.client.post(url, {"fingerprint": "x" * 64}).status_code, 409)
        self.assertEqual(self.client.post(url).status_code, 409)

        self.fake.text = ROADMAP + "\nA later change.\n"
        self.assertEqual(self.client.post(url, {"fingerprint": original}).status_code, 409)
        self.fake.text = ROADMAP

        self.revision_mock.return_value = SHA
        self.assertEqual(self.client.post(url, {"fingerprint": original}).status_code, 409)
        self.revision_mock.return_value = None

        ImprovementPullRequest.objects.update(state="closed", merge_sha="")
        self.assertEqual(self.client.post(url, {"fingerprint": original}).status_code, 409)
        ImprovementPullRequest.objects.update(state="merged", merge_sha=SHA)

        extra = self.improvement(roadmap_id="J27", number=9)
        self.assertEqual(self.client.post(url, {"fingerprint": original}).status_code, 409)
        self.assertIsNotNone(extra.pk)
        # Unchanged inputs still download.
        current = self.fingerprint()
        self.assertEqual(self.client.post(url, {"fingerprint": current}).status_code, 200)

    def test_nothing_to_download_and_unavailable_repository_states(self):
        ImprovementProposal.objects.update(roadmap_id="")
        preview = self.client.post(reverse("web:roadmap_preview"))
        self.assertContains(preview, "auf dem aktuellen Stand")
        self.assertNotContains(preview, "Geprüften Patch herunterladen")
        self.assertEqual(
            self.client.post(reverse("web:roadmap_download"), {"fingerprint": "x"}).status_code, 409
        )
        self.fake.error = GitHubError("x", reason="unreachable")
        for name in ("roadmap_preview", "roadmap_download"):
            response = self.client.post(reverse(f"web:{name}"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "nicht erreichbar")
            self.assertContains(response, "Roadmap jetzt abgleichen")

    def test_download_rejects_changed_rollout_even_when_patch_bytes_match(self):
        self.revision_mock.return_value = SHA
        self.fake.text = self.git_apply(ROADMAP, self.reconcile().patch)
        ImprovementTracking.objects.filter(pk=self.proposal.tracking.pk).update(state="closed")
        preview = self.reconcile()
        self.assertFalse(preview.empty)
        self.revision_mock.return_value = None
        self.assertEqual(self.reconcile().patch, preview.patch)
        response = self.client.post(
            reverse("web:roadmap_download"), {"fingerprint": preview.fingerprint}
        )
        self.assertContains(response, "seit der Vorschau geändert", status_code=409)

    def test_unreadable_token_shows_recoverable_error_through_both_endpoints(self):
        with (
            patch.object(roadmap_sync, "GitHubClient", GitHubClient),
            patch.object(Connection, "get_secret", side_effect=SecretUnreadable("retired key")),
        ):
            for name in ("roadmap_preview", "roadmap_download"):
                response = self.client.post(reverse(f"web:{name}"))
                self.assertContains(response, "Roadmap jetzt abgleichen")
                self.assertNotContains(response, "retired key")

    def test_findings_are_shown_to_the_person(self):
        self.improvement(roadmap_id="J99", number=3)
        preview = self.client.post(reverse("web:roadmap_preview"))
        self.assertContains(preview, "J99")
        self.assertContains(preview, "kommt nicht in der Backlog-Tabelle vor")
