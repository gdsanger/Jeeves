from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.context.models import Matter
from jeeves.orchestration import capability_checks, improvements
from jeeves.orchestration import capability_observations as observations
from jeeves.orchestration.models import ImprovementProposal, Task


class ImprovementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="christian")
        cls.other = get_user_model().objects.create_user(username="other")

    def gap(self, title="Vertragsfristen", user=None):
        user = user or self.user
        matter = Matter.objects.create(on_behalf_of=user, title="Vertragsprüfung")
        task = Task.objects.create(
            name=capability_checks.NAME,
            kind=Task.Kind.CAPABILITY,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            status=Task.Status.DONE,
            on_behalf_of=user,
            result={"status": "gap", "evidence": "Vertragsfristen manuell überwachen."},
        )
        return observations.confirm(task.pk, user=user, title=title).gap

    def test_prepare_is_idempotent_and_reuses_a_proposal_after_group_merge(self):
        original = self.gap()
        proposal = improvements.prepare(original.pk, user=self.user)
        self.assertEqual(improvements.prepare(original.pk, user=self.user), proposal)
        target = self.gap("Fristen")
        observations.merge(original.pk, target.pk, user=self.user)
        self.assertEqual(improvements.prepare(target.pk, user=self.user), proposal)
        self.assertEqual(improvements.evidence_basis(proposal)["frequency"]["total"], 2)
        self.assertEqual(ImprovementProposal.objects.count(), 1)

    def test_approval_and_revision_guards(self):
        proposal = improvements.prepare(self.gap().pk, user=self.user)

        def review(obj, action, brief=""):
            return improvements.review(
                obj.pk,
                user=self.user,
                expected_revision=obj.revision,
                action=action,
                title=obj.title,
                brief=brief,
            )

        with self.assertRaisesRegex(improvements.ReviewError, "missing_brief"):
            review(proposal, "approve")
        discussing = review(proposal, "discuss", "Vertragsfristen anzeigen")
        self.assertEqual(discussing.status, ImprovementProposal.Status.DISCUSS)
        with self.assertRaisesRegex(improvements.ReviewError, "stale"):
            review(proposal, "approve", "Veralteter Text")
        approved = review(discussing, "approve", discussing.brief)
        self.assertEqual(approved.status, ImprovementProposal.Status.APPROVED)
        self.assertIsNotNone(approved.decided_at)
        with self.assertRaisesRegex(improvements.ReviewError, "state"):
            review(approved, "save", "Nachträglich geändert")
        reopened = review(approved, "reopen")
        self.assertEqual(reopened.status, ImprovementProposal.Status.DRAFT)
        self.assertIsNone(reopened.decided_at)
        entry = AuditEntry.objects.get(action="orchestration.improvement_approve")
        self.assertEqual(entry.actor_user, self.user)
        self.assertNotIn(approved.brief, str(entry.details))

    def test_defer_decline_and_reopen_from_the_ui(self):
        gap = self.gap()
        self.client.force_login(self.user)
        prepare = reverse("web:improvement_prepare", args=[gap.pk])
        self.assertEqual(self.client.get(prepare).status_code, 405)
        response = self.client.post(prepare)
        proposal = ImprovementProposal.objects.get()
        url = reverse("web:improvement", args=[proposal.pk])
        self.assertRedirects(response, url)
        self.assertContains(self.client.get(url), "Für die Planung freigeben")
        for action, expected in (
            ("defer", "deferred"),
            ("reopen", "draft"),
            ("decline", "declined"),
        ):
            with self.subTest(action=action):
                self.assertRedirects(
                    self.client.post(
                        url,
                        {
                            "action": action,
                            "revision": proposal.revision,
                            "title": proposal.title,
                        },
                    ),
                    url,
                )
                proposal.refresh_from_db()
                self.assertEqual(proposal.status, expected)
        index = reverse("web:improvements")
        self.assertContains(self.client.get(index, {"status": "declined"}), proposal.title)
        self.assertNotContains(self.client.get(index, {"status": "deferred"}), proposal.title)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"action": "reopen"}).status_code, 404)
        self.assertEqual(self.client.post(prepare).status_code, 404)
