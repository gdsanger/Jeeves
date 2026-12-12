import json

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import override_settings

from jeeves.agents.tests import SequenceProvider, TempDefinitions, write_agent
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.audit.models import AuditEntry
from jeeves.orchestration import service
from jeeves.orchestration.models import Suggestion, Task
from jeeves.orchestration.tests import Jobs
from jeeves.skills.tests import write_skill
from jeeves.storage.models import Upload

RANK_RESULT = {
    "type": "object",
    "properties": {"ranking": {"type": "array"}},
    "required": ["ranking"],
}


def offering_skill(root, name, label, **extra):
    meta = {
        "category": "C",
        "model": {"provider": "fake", "model": "fake-model"},
        "input_schema": {"type": "object"},
        "result_schema": {"type": "object"},
        "label": label,
        **extra,
    }
    write_skill(root, name=name, meta=meta, front={"name": name, "description": label})


def rank_envelope(*names):
    return json.dumps(
        {
            "status": "ok",
            "result": {"ranking": [{"skill": n, "reason": f"Passt: {n}"} for n in names]},
            "confidence": 0.8,
            "reasoning": "",
            "title": "Vorschläge",
        }
    )


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_SUGGESTION_SKILL="ranker",
)
class SuggestionTests(TempDefinitions):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user("christian")
        ModelPrice.objects.create(
            provider="fake",
            model="fake-model",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=1,
            output_per_mtok=1,
        )
        skills = self.root / "skills"
        offering_skill(skills, "beleg", "Als Eingangsbeleg nach KiGis", suggest_for=["upload"])
        offering_skill(skills, "buchen", "In MoneyPlan buchen", suggest_for=["upload"])
        offering_skill(skills, "ablegen", "Nur ablegen, Wiedervorlage", suggest_for=["upload"])
        offering_skill(skills, "briefing", "Tages-Briefing", quick_action=True)
        offering_skill(skills, "ranker", "Sortieren", result_schema=RANK_RESULT)
        self.upload = Upload.objects.create(
            file="uploads/aa/x",
            sha256="a" * 64,
            original_name="Rechnung_Hetzner.pdf",
            content_type="application/pdf",
            size=10,
            uploaded_by=self.user,
        )

    def offer(self, q, upload=None):
        with self.captureOnCommitCallbacks(execute=True):
            return service.offer_for_upload(upload or self.upload, by_user=self.user)

    def test_upload_offers_every_candidate_and_queues_a_ranking(self):
        with Jobs(self) as q:
            offered = self.offer(q)
        self.assertEqual([s.name for s in offered], ["ablegen", "beleg", "buchen"])
        first = offered[0]
        self.assertEqual(first.inputs["upload_urn"], str(self.upload.urn))
        self.assertEqual(first.inputs["instruction"], first.label)
        ranking = Task.objects.get()
        self.assertEqual((ranking.name, ranking.followup), ("ranker", "rank_suggestions"))
        self.assertEqual(len(ranking.inputs["candidates"]), 3)
        self.assertEqual(len(q.queue), 1)

    def test_ranking_reorders_but_cannot_add(self):
        with (
            Jobs(self) as q,
            override_provider(
                "fake", SequenceProvider([rank_envelope("beleg", "erfunden", "buchen")])
            ),
        ):
            self.offer(q)
            q.drain()
        names = list(Suggestion.objects.filter(status="offered").values_list("name", flat=True))
        self.assertEqual(names, ["beleg", "buchen", "ablegen"])
        self.assertEqual(Suggestion.objects.get(name="beleg").reason, "Passt: beleg")
        self.assertFalse(Suggestion.objects.filter(name="erfunden").exists())

    def test_single_candidate_needs_no_ranking(self):
        for name in ("buchen", "ablegen"):
            meta = yaml.safe_load((self.root / "skills" / name / "jeeves.yaml").read_text())
            meta.pop("suggest_for")
            (self.root / "skills" / name / "jeeves.yaml").write_text(yaml.safe_dump(meta))
        with Jobs(self) as q:
            self.assertEqual(len(self.offer(q)), 1)
        self.assertEqual(q.queue, [])

    def test_accepting_starts_a_user_task_and_dismisses_the_rest(self):
        with Jobs(self) as q:
            offered = self.offer(q)
            q.queue.clear()
            with self.captureOnCommitCallbacks(execute=True):
                task = service.accept_suggestion(offered[1], by_user=self.user)
        self.assertEqual((task.kind, task.name, task.origin), ("skill", "beleg", "user"))
        self.assertEqual(task.origin_urn, str(self.upload.urn))
        self.assertEqual(task.inputs["filename"], "Rechnung_Hetzner.pdf")
        statuses = dict(Suggestion.objects.values_list("name", "status"))
        self.assertEqual(
            statuses, {"beleg": "accepted", "ablegen": "dismissed", "buchen": "dismissed"}
        )
        self.assertTrue(
            AuditEntry.objects.filter(action="orchestration.suggestion_accepted").exists()
        )
        with self.assertRaises(service.OfferError):
            service.accept_suggestion(offered[0], by_user=self.user)

    def test_new_upload_replaces_old_offers(self):
        other = Upload.objects.create(
            file="uploads/bb/y",
            sha256="b" * 64,
            original_name="b.pdf",
            content_type="application/pdf",
            size=1,
            uploaded_by=self.user,
        )
        with Jobs(self) as q:
            self.offer(q)
            self.offer(q, upload=other)
        offered = service.offered_suggestions(self.user)
        self.assertEqual({s.source_urn for s in offered}, {str(other.urn)})
        self.assertEqual(len(offered), 3)

    def test_dismiss(self):
        with Jobs(self) as q:
            self.offer(q)
        self.assertEqual(service.dismiss_suggestions(str(self.upload.urn), by_user=self.user), 3)
        self.assertEqual(service.offered_suggestions(self.user), [])

    def test_quick_actions(self):
        write_agent(
            self.root / "agents",
            name="morgen",
            meta={
                "model": {"provider": "fake", "model": "fake-model"},
                "skills": ["beleg"],
                "label": "Morgen-Briefing",
                "quick_action": True,
            },
        )
        offers = service.quick_actions()
        self.assertEqual(
            [(o["kind"], o["name"]) for o in offers], [("agent", "morgen"), ("skill", "briefing")]
        )
        with Jobs(self) as q, self.captureOnCommitCallbacks(execute=True):
            task = service.run_quick_action("skill", "briefing", by_user=self.user)
        self.assertEqual((task.inputs, task.origin), ({}, "user"))
        with self.assertRaises(service.OfferError):
            service.run_quick_action("skill", "beleg", by_user=self.user)
        with self.assertRaises(service.OfferError):
            service.run_quick_action("skill", "../x", by_user=self.user)
        self.assertEqual(len(q.queue), 1)

    def test_ranking_failure_keeps_the_default_order(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider(["kaputt"])):
            self.offer(q)
            q.drain()
        names = list(Suggestion.objects.values_list("name", flat=True))
        self.assertEqual(names, ["ablegen", "beleg", "buchen"])

    def test_apply_ranking_ignores_garbage(self):
        self.assertEqual(service.apply_ranking("jeeves:upload:1", None), 0)
        self.assertEqual(service.apply_ranking("jeeves:upload:1", {"ranking": [1, "x"]}), 0)
