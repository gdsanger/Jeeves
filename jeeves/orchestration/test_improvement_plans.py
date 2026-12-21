from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.context.models import Matter
from jeeves.orchestration import capability_checks, improvements
from jeeves.orchestration import capability_observations as observations
from jeeves.orchestration.models import ImprovementProposal, ImprovementVerificationPlan, Task

VALUES = {
    "expected_outcome": "Fristen erscheinen automatisch.",
    "verification_check": "Zehn Verträge prüfen.",
    "baseline": "Heute 4 von 10 Fristen übersehen.",
    "observation_window": "14 Tage nach der Bereitstellung",
}


class VerificationPlanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="christian")
        cls.other = get_user_model().objects.create_user(username="other")
        matter = Matter.objects.create(on_behalf_of=cls.user, title="Vertragsprüfung")
        task = Task.objects.create(
            name=capability_checks.NAME,
            kind=Task.Kind.CAPABILITY,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            status=Task.Status.DONE,
            on_behalf_of=cls.user,
            result={"status": "gap", "evidence": "Fristen manuell überwachen."},
        )
        gap = observations.confirm(task.pk, user=cls.user, title="Vertragsfristen").gap
        cls.proposal = improvements.prepare(gap.pk, user=cls.user)

    def save(self, revision, **overrides):
        return improvements.save_verification_plan(
            self.proposal.pk,
            user=self.user,
            expected_revision=revision,
            **{**VALUES, **overrides},
        )

    def post(self, revision, **overrides):
        data = {f"plan-{k}": v for k, v in {**VALUES, **overrides}.items()}
        data["plan-revision"] = revision
        return self.client.post(reverse("web:improvement_plan", args=[self.proposal.pk]), data)

    def test_empty_plan_page_opens_and_saved_values_survive_reload(self):
        self.client.force_login(self.user)
        url = reverse("web:improvement", args=[self.proposal.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["plan_form"].initial["revision"], 0)
        self.assertEqual(self.post(0).status_code, 302)
        page = self.client.get(url)
        for value in VALUES.values():
            self.assertContains(page, value)
        self.assertEqual(page.context["plan_form"].initial["revision"], 1)

    def test_plan_leaves_proposal_revision_and_approval_flow_intact(self):
        proposal = improvements.review(
            self.proposal.pk,
            user=self.user,
            expected_revision=self.proposal.revision,
            action="approve",
            title="Fristen",
            brief="Fristen anzeigen",
        )
        self.save(0)
        after = ImprovementProposal.objects.get(pk=proposal.pk)
        self.assertEqual(after.revision, proposal.revision)
        self.assertEqual(after.status, ImprovementProposal.Status.APPROVED)

    def test_stale_first_and_later_saves_keep_the_first_values(self):
        self.save(0)
        with self.assertRaisesRegex(improvements.ReviewError, "stale"):
            self.save(0, verification_check="Überschrieben")
        self.save(1, verification_check="Neue Prüfung")
        with self.assertRaisesRegex(improvements.ReviewError, "stale"):
            self.save(1, verification_check="Veraltet")
        plan = ImprovementVerificationPlan.objects.get()
        self.assertEqual((plan.verification_check, plan.revision), ("Neue Prüfung", 2))

    def test_stale_post_redirects_with_message(self):
        self.client.force_login(self.user)
        self.save(0)
        response = self.post(0, verification_check="Überschrieben", baseline="x")
        self.assertRedirects(response, reverse("web:improvement", args=[self.proposal.pk]))
        self.assertEqual(
            ImprovementVerificationPlan.objects.get().verification_check,
            VALUES["verification_check"],
        )

    def test_all_fields_are_required(self):
        self.client.force_login(self.user)
        response = self.post(0, baseline="  ")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ImprovementVerificationPlan.objects.exists())
        with self.assertRaisesRegex(improvements.ReviewError, "invalid"):
            self.save(0, observation_window=" ")

    def test_proposal_can_be_approved_from_an_invalid_plan_response(self):
        self.client.force_login(self.user)
        response = self.post(0, baseline="")
        detail_url = reverse("web:improvement", args=[self.proposal.pk])
        self.assertContains(
            response, f'<form method="post" action="{detail_url}">', status_code=400
        )
        approved = self.client.post(
            detail_url,
            {
                "revision": response.context["form"].initial["revision"],
                "action": "approve",
                "title": self.proposal.title,
                "brief": "Fristen anzeigen",
            },
        )
        self.assertRedirects(approved, detail_url)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, ImprovementProposal.Status.APPROVED)

    def test_other_user_gets_404_and_cannot_write(self):
        self.save(0)
        self.client.force_login(self.other)
        url = reverse("web:improvement", args=[self.proposal.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.post(1, verification_check="Fremd").status_code, 404)
        self.assertEqual(
            ImprovementVerificationPlan.objects.get().verification_check,
            VALUES["verification_check"],
        )

    def test_anonymous_post_is_redirected_to_login(self):
        self.assertEqual(self.post(0).status_code, 302)
        self.assertFalse(ImprovementVerificationPlan.objects.exists())

    def test_audit_holds_no_plan_text(self):
        self.save(0)
        entry = AuditEntry.objects.get(action="orchestration.improvement_plan_saved")
        self.assertEqual(entry.actor_user, self.user)
        self.assertEqual(entry.object_urn, str(self.proposal.urn))
        self.assertEqual(entry.details, {"plan_revision": 1})
