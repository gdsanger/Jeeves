import json
from datetime import timedelta

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from jeeves.agents.tests import SequenceProvider, TempDefinitions, write_agent
from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.audit.models import AuditEntry
from jeeves.context.models import Source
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


def read(upload, status=Source.Status.INDEXED):
    """The index job has been through the upload (ADR 0093): offers are ranked at once."""
    Source.objects.update_or_create(
        urn=str(upload.urn),
        defaults={"kind": "upload", "title": upload.original_name, "status": status},
    )
    return upload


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
        read(self.upload)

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
        read(other)
        with Jobs(self) as q:
            self.offer(q)
            self.offer(q, upload=other)
        offered = service.open_upload_offers(self.user)
        self.assertEqual({s.source_urn for s in offered}, {str(other.urn)})
        self.assertEqual(len(offered), 3)
        # Its ranking is under way: the dock says it is looking (ADR 0093).
        self.assertEqual(service.uploads_being_read(self.user), {str(other.urn): "b.pdf"})
        self.assertEqual(service.offered_suggestions(self.user), [])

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


def fit_envelope(*entries):
    return json.dumps(
        {
            "status": "ok",
            "result": {
                "ranking": [{"skill": n, "fit": fit, "reason": f"{fit}: {n}"} for n, fit in entries]
            },
            "confidence": 0.8,
            "reasoning": "",
            "title": "Vorschläge",
        }
    )


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_SUGGESTION_SKILL="ranker",
)
class FittingSkillTests(TempDefinitions):
    """ADR 0067: declarations filter what may be offered, the ranking judges the fit, the
    person's words are optional and only guide."""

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
        offering_skill(skills, "archiv", "Privat archivieren", suggest_for=["upload"])
        mail_schema = {"type": "object", "properties": {"mail_urn": {"type": "string"}}}
        offering_skill(
            skills, "issue", "Als Issue nach Agira", suggest_for=["mail"], input_schema=mail_schema
        )
        offering_skill(
            skills,
            "antwort",
            "Antwort als Entwurf",
            suggest_for=["mail"],
            input_schema={**mail_schema, "additionalProperties": False},
        )
        offering_skill(skills, "ranker", "Sortieren", result_schema=RANK_RESULT)
        self.upload = Upload.objects.create(
            file="uploads/aa/x",
            sha256="a" * 64,
            original_name="Laborrechnung.pdf",
            content_type="application/pdf",
            size=10,
            uploaded_by=self.user,
        )
        read(self.upload)

    def offer_upload(self, instruction=""):
        with self.captureOnCommitCallbacks(execute=True):
            return service.offer_for_upload(self.upload, instruction=instruction, by_user=self.user)

    def test_persons_words_reach_the_suggestions_and_the_ranking(self):
        with Jobs(self):
            offered = self.offer_upload("archivieren")
        self.assertEqual({s.inputs["instruction"] for s in offered}, {"archivieren"})
        ranking = Task.objects.get(name="ranker")
        self.assertEqual(ranking.inputs["instruction"], "archivieren")
        self.assertEqual(ranking.inputs["kind"], "upload")

    def test_without_words_the_label_is_the_instruction_and_the_ranking_gets_none(self):
        with Jobs(self):
            offered = self.offer_upload()
        self.assertEqual({s.inputs["instruction"] for s in offered}, {s.label for s in offered})
        self.assertNotIn("instruction", Task.objects.get(name="ranker").inputs)

    def test_unlikely_goes_last_and_stays_out_of_the_dock(self):
        envelope = fit_envelope(("buchen", "unlikely"), ("archiv", "good"), ("beleg", "possible"))
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope])):
            self.offer_upload()
            q.drain()
        ordered = Suggestion.objects.filter(status="offered")
        self.assertEqual(
            [(s.name, s.fit) for s in ordered],
            [
                ("archiv", "good"),
                ("beleg", "possible"),
                ("buchen", "unlikely"),
            ],
        )
        self.assertEqual(
            [s.name for s in service.offered_suggestions(self.user)], ["archiv", "beleg"]
        )

    def test_an_unknown_fit_is_left_empty(self):
        service.offer(
            "jeeves:upload:1",
            service.upload_candidates(),
            inputs={},
            ranking_inputs=None,
            instruction=False,
            by_user=self.user,
        )
        service.apply_ranking(
            "jeeves:upload:1", {"ranking": [{"skill": "beleg", "fit": "perfekt", "reason": "x"}]}
        )
        self.assertEqual(Suggestion.objects.get(name="beleg").fit, "")

    @override_settings(JEEVES_SKILLS_DISABLED=["buchen"])
    def test_a_disabled_skill_is_never_a_candidate(self):
        with Jobs(self):
            offered = self.offer_upload()
        self.assertNotIn("buchen", {s.name for s in offered})
        names = {c["skill"] for c in Task.objects.get(name="ranker").inputs["candidates"]}
        self.assertEqual(names, {"beleg", "archiv"})

    def test_mail_offers_are_ranked_and_stay_out_of_the_dock(self):
        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            offered = service.offer_for_mail("jeeves:mail:7", by_user=self.user)
        self.assertEqual({s.name for s in offered}, {"issue", "antwort"})
        self.assertEqual({tuple(s.inputs) for s in offered}, {("mail_urn",)})
        ranking = Task.objects.get(name="ranker")
        self.assertEqual(
            (ranking.inputs["kind"], ranking.inputs["mail_urn"]), ("mail", "jeeves:mail:7")
        )
        self.assertEqual(service.offered_suggestions(self.user), [])

    def test_a_hint_for_a_mail_reaches_only_skills_that_take_it(self):
        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            service.offer_for_mail("jeeves:mail:7", instruction="Bug melden", by_user=self.user)
        self.assertEqual(Suggestion.objects.get(name="issue").inputs["instruction"], "Bug melden")
        self.assertNotIn("instruction", Suggestion.objects.get(name="antwort").inputs)

    def test_a_new_upload_keeps_the_offers_for_a_mail(self):
        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            service.offer_for_mail("jeeves:mail:7", by_user=self.user)
            self.offer_upload()
        self.assertEqual(
            Suggestion.objects.filter(source_urn="jeeves:mail:7", status="offered").count(), 2
        )

    def test_offering_again_takes_the_new_words(self):
        with Jobs(self):
            self.offer_upload()
            self.offer_upload("an KiGis")
        self.assertEqual(Suggestion.objects.get(name="beleg").inputs["instruction"], "an KiGis")

    def test_todo_offers_are_ranked_with_two_candidates(self):
        todo_schema = {"type": "object", "properties": {"todo_urn": {"type": "string"}}}
        for name in ("agira", "kigis"):
            offering_skill(
                self.root / "skills", name, name, suggest_for=["todo"], input_schema=todo_schema
            )
        from jeeves.orchestration import todos

        with Jobs(self), self.captureOnCommitCallbacks(execute=True):
            todo = todos.capture("Kalle: TCC-Export hakt", by_user=self.user)
        ranking = Task.objects.get(name="ranker")
        self.assertEqual(
            (ranking.inputs["kind"], ranking.inputs["todo_urn"]), ("todo", str(todo.urn))
        )


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_SUGGESTION_SKILL="ranker",
)
class ReadBeforeRankingTests(TempDefinitions):
    """ADR 0093: an upload's offers are ranked on its content, not on its name, and the dock
    says it is looking instead of showing them unranked."""

    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user("christian")
        skills = self.root / "skills"
        offering_skill(skills, "beleg", "Als Eingangsbeleg nach KiGis", suggest_for=["upload"])
        offering_skill(skills, "archiv", "Privat archivieren", suggest_for=["upload"])
        offering_skill(skills, "ranker", "Sortieren", result_schema=RANK_RESULT)
        self.upload = Upload.objects.create(
            file="uploads/aa/x",
            sha256="a" * 64,
            original_name="20260829123823_001.pdf",
            content_type="application/pdf",
            size=10,
            uploaded_by=self.user,
        )
        self.rankings = Task.objects.filter(followup=Task.Followup.RANK_SUGGESTIONS)

    def offer(self):
        with self.captureOnCommitCallbacks(execute=True):
            return service.offer_for_upload(self.upload, by_user=self.user)

    def test_unread_upload_is_not_ranked_and_the_dock_waits(self):
        with Jobs(self):
            self.offer()
        self.assertFalse(self.rankings.exists())
        self.assertEqual(
            service.uploads_being_read(self.user), {str(self.upload.urn): "20260829123823_001.pdf"}
        )
        self.assertEqual(service.offered_suggestions(self.user), [])

    def test_reading_done_ranks_once(self):
        with Jobs(self):
            self.offer()
            read(self.upload)
            with self.captureOnCommitCallbacks(execute=True):
                first = service.rank_upload_offers(self.upload)
                second = service.rank_upload_offers(self.upload)
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(self.rankings.count(), 1)

    def test_vision_still_reading_waits(self):
        with Jobs(self):
            self.offer()
            read(self.upload, Source.Status.READING)
            self.assertIsNone(service.rank_upload_offers(self.upload))
        self.assertIn(str(self.upload.urn), service.uploads_being_read(self.user))

    def test_ranked_offers_show_and_a_failed_ranking_shows_them_unranked(self):
        with Jobs(self):
            self.offer()
            read(self.upload)
            with self.captureOnCommitCallbacks(execute=True):
                service.rank_upload_offers(self.upload)
        self.assertEqual(service.offered_suggestions(self.user), [])
        self.rankings.update(status=Task.Status.FAILED)
        self.assertEqual(service.uploads_being_read(self.user), {})
        self.assertEqual(len(service.offered_suggestions(self.user)), 2)

    @override_settings(JEEVES_SUGGESTION_WAIT_SECONDS=60)
    def test_the_dock_waits_only_so_long(self):
        with Jobs(self):
            self.offer()
        Suggestion.objects.update(created_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(service.uploads_being_read(self.user), {})
        self.assertEqual(len(service.offered_suggestions(self.user)), 2)
