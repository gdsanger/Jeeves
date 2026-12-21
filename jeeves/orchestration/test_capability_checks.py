from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from jeeves.approvals.models import Proposal
from jeeves.context.models import Matter
from jeeves.orchestration import capability_checks, jobs
from jeeves.orchestration.models import CapabilityObservation, CaseBrief, SupportCase, Task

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


class UnclearProposalCheckTests(TestCase):
    """ADR 0136: an unclear proposal can be checked like a case and offers the check."""

    def setUp(self):
        users = get_user_model()
        self.user = users.objects.create_user(username="christian")
        self.other = users.objects.create_user(username="other")
        self.client.force_login(self.user)

    def _proposal(self, user, status=Proposal.Status.UNCLEAR):
        return Proposal.objects.create(
            skill="sentry-to-agira",
            run_urn="jeeves:run:999999",
            category="C",
            status=status,
            title="UISONLINE-W3: Fehlgeschlagene Anmeldung (handled), nicht actionable",
            summary="Eine behandelte AuthenticationException, kein Anwendungsfehler.",
            fingerprint="f",
            on_behalf_of=user,
        )

    def test_unclear_proposal_offers_the_check(self):
        proposal = self._proposal(self.user)
        url = reverse("web:capability_check", args=["proposal", proposal.pk])
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, url)
        self.assertContains(page, "Fehlt Jeeves etwas?")

    def test_check_uses_proposal_text_and_hint_and_keeps_it_open(self):
        proposal = self._proposal(self.user)
        url = reverse("web:capability_check", args=["proposal", proposal.pk])
        hint = "Jeeves sollte solche Sentry-Fehler selbst in Sentry ignorieren können."
        with patch("jeeves.orchestration.service._enqueue"):
            self.assertRedirects(self.client.post(url, {"hint": hint}), url)
        task = capability_checks.latest(proposal, self.user)
        answer = {**GAP, "evidence": hint}
        with patch(
            "jeeves.ai.gateway.complete_structured", return_value=SimpleNamespace(data=answer)
        ) as model:
            jobs.run_task(task.pk)
        payload = model.call_args.kwargs["messages"][0].content
        self.assertIn("AuthenticationException", payload)
        self.assertIn(hint, payload)
        task.refresh_from_db()
        self.assertEqual(task.result["status"], "gap")
        page = self.client.get(url)
        self.assertContains(page, "Mögliche Funktionslücke")
        self.assertContains(page, reverse("web:proposal", args=[proposal.pk]))
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.UNCLEAR)

    def test_confirmed_gap_from_a_proposal_links_back(self):
        proposal = self._proposal(self.user)
        url = reverse("web:capability_check", args=["proposal", proposal.pk])
        with patch("jeeves.orchestration.service._enqueue"):
            self.client.post(url, {"hint": QUOTE})
        task = capability_checks.latest(proposal, self.user)
        with patch("jeeves.ai.gateway.complete_structured", return_value=SimpleNamespace(data=GAP)):
            jobs.run_task(task.pk)
        response = self.client.post(
            reverse("web:capability_observation", args=[task.pk]), {"title": "Sentry ignorieren"}
        )
        self.assertEqual(response.status_code, 302)
        gap = self.client.get(response["Location"])
        self.assertContains(gap, reverse("web:proposal", args=[proposal.pk]))

    def test_closed_proposal_keeps_a_link_to_its_check(self):
        proposal = self._proposal(self.user, status=Proposal.Status.DISMISSED)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertNotContains(page, "Fehlt Jeeves etwas?")
        capability_checks.start(proposal, user=self.user, hint="")
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(page, "Fähigkeitsprüfung öffnen")

    def test_other_users_proposal_cannot_be_checked(self):
        proposal = self._proposal(self.other)
        url = reverse("web:capability_check", args=["proposal", proposal.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertFalse(Task.objects.exists())


class MatchNextStepTests(UnclearProposalCheckTests):
    """ADR 0137: a found capability is never a dead end."""

    def _checked(self, answer, offered=False):
        proposal = self._proposal(self.user)
        url = reverse("web:capability_check", args=["proposal", proposal.pk])
        with patch("jeeves.orchestration.service._enqueue"):
            self.client.post(url, {"hint": QUOTE})
        task = capability_checks.latest(proposal, self.user)
        with (
            patch("jeeves.orchestration.casework.offered", return_value=offered),
            patch(
                "jeeves.ai.gateway.complete_structured",
                return_value=SimpleNamespace(data=answer),
            ) as model,
        ):
            jobs.run_task(task.pk)
        task.refresh_from_db()
        return proposal, url, task, model.call_args.kwargs["messages"][0].content

    def test_case_worker_is_not_offered_where_it_cannot_run(self):
        answer = {**GAP, "assessment": "match", "capability_id": "resolve-unclear-case"}
        _proposal, _url, task, payload = self._checked(answer, offered=False)
        self.assertNotIn("resolve-unclear-case", payload)
        self.assertEqual(task.result["status"], "unclear")

    def test_usable_case_worker_links_to_the_proposal(self):
        answer = {**GAP, "assessment": "match", "capability_id": "resolve-unclear-case"}
        proposal, url, task, payload = self._checked(answer, offered=True)
        self.assertIn("resolve-unclear-case", payload)
        self.assertIn(task.result["status"], ("available", "setup"))
        with patch("jeeves.orchestration.casework.offered", return_value=True):
            page = self.client.get(url)
        self.assertContains(page, reverse("web:proposal", args=[proposal.pk]) + "#wie-weiter")
        self.assertContains(page, "Fähigkeit hier nutzen")

    def test_person_can_collect_a_match_as_gap(self):
        answer = {**GAP, "assessment": "match", "capability_id": "search-work"}
        proposal, url, task, _payload = self._checked(answer)
        page = self.client.get(url)
        self.assertContains(page, "Trotzdem als Funktionslücke sammeln")
        self.assertContains(page, "nicht direkt starten")
        target = reverse("web:capability_observation", args=[task.pk])
        self.client.post(target, {"title": "Sentry-Fehler ignorieren"})
        self.assertFalse(CapabilityObservation.objects.exists())
        response = self.client.post(target, {"title": "Sentry-Fehler ignorieren", "override": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CapabilityObservation.objects.get().task_id, task.pk)
        self.assertContains(self.client.get(url), "Gesammelten Befund öffnen")

    def test_unclear_check_keeps_the_note_and_can_be_collected(self):
        answer = {**GAP, "assessment": "unclear", "evidence": ""}
        _proposal, url, task, _payload = self._checked(answer)
        self.assertEqual(task.result["status"], "unclear")
        self.assertEqual(task.result["evidence"], QUOTE)
        self.assertContains(self.client.get(url), "Trotzdem als Funktionslücke sammeln")
        target = reverse("web:capability_observation", args=[task.pk])
        self.client.post(target, {"title": "Sentry nicht actionable", "override": "1"})
        self.assertEqual(CapabilityObservation.objects.get().task_id, task.pk)

    def test_unclear_check_without_note_offers_nothing_to_collect(self):
        self.assertEqual(
            capability_checks.with_note({"status": "unclear"}, {"title": "x" * 20}),
            {"status": "unclear"},
        )
