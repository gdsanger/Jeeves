from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.context.models import Matter
from jeeves.orchestration import capability_assessments as assessments
from jeeves.orchestration import capability_checks, jobs
from jeeves.orchestration import capability_observations as observations
from jeeves.orchestration.models import CapabilityObservation, Task

QUOTE = "Die Frist habe ich manuell in einer Wiedervorlage erfasst."


def answer(observation_id, capability_id="track-commitments"):
    return {
        "impact": {
            "level": "medium",
            "reason": "Manuelle Wiedervorlage.",
            "observation_ids": [observation_id],
        },
        "effort": {
            "level": "medium",
            "reason": "Zusagen und Fristen verbinden.",
            "capability_ids": [capability_id],
        },
    }


class EstimateTests(SimpleTestCase):
    def test_only_real_observations_and_capabilities_support_an_estimate(self):
        labels = {"track-commitments": "Track commitments"}
        result = assessments.validate(answer(4), observation_ids={4}, labels=labels)
        self.assertEqual(result["impact"]["observation_ids"], [4])
        self.assertEqual(result["effort"]["capabilities"], ["Track commitments"])
        result = assessments.validate(answer(5, "invented"), observation_ids={4}, labels=labels)
        self.assertEqual(result["impact"]["level"], "unknown")
        self.assertEqual(result["effort"]["level"], "unknown")
        self.assertIsNone(assessments.validate({"impact": 7}, observation_ids={4}, labels=labels))


class AssessCapabilityGapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="christian")
        cls.other = get_user_model().objects.create_user(username="other")

    def observe(self, matter=None, group=None):
        matter = matter or Matter.objects.create(
            on_behalf_of=self.user, title="Vertrag", notes=QUOTE
        )
        task = Task.objects.create(
            name=capability_checks.NAME,
            kind=Task.Kind.CAPABILITY,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            status=Task.Status.DONE,
            on_behalf_of=self.user,
            result={"status": "gap", "evidence": QUOTE, "explanation": "Vertragsfristen prüfen."},
        )
        return observations.confirm(
            task.pk, user=self.user, title="Vertragsfristen", group_id=group.pk if group else None
        )

    def test_frequency_uses_first_confirmation_per_source(self):
        now = timezone.now()
        matter = Matter.objects.create(on_behalf_of=self.user, title="A", notes=QUOTE)
        first = self.observe(matter)
        CapabilityObservation.objects.filter(pk=first.pk).update(
            created_at=now - timedelta(days=91)
        )
        self.observe(matter, first.gap)
        self.observe(group=first.gap)
        self.assertEqual(assessments.frequency(first.gap, now=now), {"total": 2, "recent": 1})
        cutoff = now - timedelta(days=90)
        CapabilityObservation.objects.filter(pk=first.pk).update(created_at=cutoff)
        self.assertEqual(assessments.frequency(first.gap, now=now), {"total": 2, "recent": 2})

    def test_owned_detail_requests_one_assessment_and_marks_it_stale_after_new_evidence(self):
        row = self.observe()
        group = row.gap
        self.client.force_login(self.user)
        detail = reverse("web:capability_gap", args=[group.pk])
        action = reverse("web:capability_gap_assess", args=[group.pk])
        self.assertContains(self.client.get(detail), "Häufigkeit")
        self.assertEqual(self.client.get(action).status_code, 405)
        with patch("jeeves.orchestration.service._enqueue") as enqueue:
            self.assertRedirects(self.client.post(action), detail)
            self.assertRedirects(self.client.post(action), detail)
            enqueue.assert_called_once()
        task = assessments.latest(group, self.user)
        with patch(
            "jeeves.ai.gateway.complete_structured",
            return_value=SimpleNamespace(data=answer(row.pk)),
        ) as model:
            jobs.run_task(task.pk)
            model.assert_called_once()
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.DONE)
        self.assertEqual(task.result["impact"]["level"], "medium")
        self.assertFalse(assessments.is_stale(group, task.result))
        self.assertContains(self.client.get(detail), "Manuelle Wiedervorlage.")
        self.observe(group=group)
        self.assertContains(self.client.get(detail), "Seit dieser Einschätzung")
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(action).status_code, 404)
        self.assertEqual(self.client.get(detail).status_code, 404)
