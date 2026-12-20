from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from jeeves.context.models import Matter
from jeeves.orchestration import capability_checks, jobs
from jeeves.orchestration.models import CaseBrief, SupportCase, Task

QUOTE = "Ich musste die Kündigungsfrist manuell überwachen."
GAP = {
    "assessment": "gap",
    "capability_id": "",
    "evidence": QUOTE,
    "explanation": "Eine automatische Fristenüberwachung könnte helfen.",
}


class AssessmentTests(SimpleTestCase):
    def test_gap_requires_a_verbatim_evidence_excerpt(self):
        evidence = {"notes": QUOTE}
        self.assertEqual(capability_checks.assess(GAP, evidence, {})["status"], "gap")
        self.assertEqual(
            capability_checks.assess(GAP, {"notes": "Andere Notiz."}, {})["status"], "unclear"
        )
        self.assertEqual(
            capability_checks.assess({**GAP, "capability_id": "invented"}, evidence, {})["status"],
            "unclear",
        )

    def test_matching_id_and_prerequisites_are_resolved_locally(self):
        result = {**GAP, "assessment": "match", "capability_id": "test-id"}
        evidence = {"notes": QUOTE}
        self.assertEqual(capability_checks.assess(result, evidence, {})["status"], "unclear")
        item = {
            "label": "Known ability",
            "prerequisites_met": False,
            "unmet": [{"type": "skill", "id": "test"}],
        }
        self.assertEqual(
            capability_checks.assess(result, evidence, {"test-id": item})["status"], "setup"
        )
        item.update(prerequisites_met=True, unmet=[])
        self.assertEqual(
            capability_checks.assess(result, evidence, {"test-id": item})["status"], "available"
        )


class CapabilityCheckTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.user = users.objects.create_user(username="christian")
        self.other = users.objects.create_user(username="other")
        self.client.force_login(self.user)

    def test_owned_sources_queue_then_show_a_grounded_result(self):
        sources = {
            "matter": Matter.objects.create(on_behalf_of=self.user, title="Vertrag", notes=QUOTE),
            "case": CaseBrief.objects.create(on_behalf_of=self.user, title="Vertrag", text=QUOTE),
            "support": SupportCase.objects.create(on_behalf_of=self.user, request_text=QUOTE),
        }
        for kind, source in sources.items():
            with self.subTest(kind=kind):
                url = reverse("web:capability_check", args=[kind, source.pk])
                with patch("jeeves.orchestration.service._enqueue") as enqueue:
                    self.assertRedirects(self.client.post(url), url)
                    self.assertRedirects(self.client.post(url), url)
                    enqueue.assert_called_once()
                task = capability_checks.latest(source, self.user)
                with patch(
                    "jeeves.ai.gateway.complete_structured", return_value=SimpleNamespace(data=GAP)
                ) as model:
                    jobs.run_task(task.pk)
                    model.assert_called_once()
                task.refresh_from_db()
                self.assertEqual(task.status, Task.Status.DONE)
                self.assertEqual(task.result["status"], "gap")
                self.assertContains(self.client.get(url), "Mögliche Funktionslücke")
                self.assertContains(self.client.get(url), QUOTE)

    def test_other_users_source_cannot_be_read_or_queued(self):
        source = Matter.objects.create(on_behalf_of=self.other, title="Privat", notes=QUOTE)
        url = reverse("web:capability_check", args=["matter", source.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertFalse(Task.objects.exists())

    def test_completed_check_cannot_overwrite_cancellation(self):
        matter = Matter.objects.create(on_behalf_of=self.user, title="Vertrag", notes=QUOTE)
        task = capability_checks.start(matter, user=self.user, hint="")

        def cancel(*args, **kwargs):
            Task.objects.filter(pk=task.pk).update(status=Task.Status.CANCELLED)
            return SimpleNamespace(data=GAP)

        with patch("jeeves.ai.gateway.complete_structured", side_effect=cancel):
            jobs.run_task(task.pk)
        task.refresh_from_db()
        self.assertEqual(task.status, Task.Status.CANCELLED)
        self.assertEqual(task.result, {})
