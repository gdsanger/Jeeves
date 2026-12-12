from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from . import service
from .models import Experience, Fact


class FactTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")

    def test_proposals_are_capped_cleaned_and_deduplicated(self):
        service.add_fact("Christian wohnt in Landshut.", by_user=self.user)
        created = service.propose_facts(
            ["christian wohnt in landshut.", "  Mag   kurze Titel. ", "x" * 400, "zu viel"],
            run_urn="jeeves:run:1",
            on_behalf_of=self.user,
        )
        self.assertEqual([f.text for f in created], ["Mag kurze Titel.", "x" * 300])
        self.assertEqual(
            service.propose_facts([""], run_urn="jeeves:run:2", on_behalf_of=self.user), []
        )
        self.assertTrue(all(f.status == Fact.Status.PROPOSED for f in created))
        self.assertEqual(
            AuditEntry.objects.filter(action="memory.fact_proposed").count(), len(created)
        )

    def test_only_confirmed_facts_reach_the_prompt(self):
        [fact] = service.propose_facts(
            ["Hund heißt Bello."], run_urn="jeeves:run:1", on_behalf_of=self.user
        )
        self.assertEqual(service.prompt_section("triage"), "")
        service.decide(fact, "confirm", by_user=self.user)
        self.assertIn("Hund heißt Bello.", service.prompt_section("triage"))
        service.decide(fact, "retire", by_user=self.user)
        self.assertEqual(service.prompt_section("triage"), "")

    def test_decisions_follow_the_state_machine(self):
        [fact] = service.propose_facts(["A"], run_urn="jeeves:run:1", on_behalf_of=self.user)
        service.decide(fact, "reject", by_user=self.user)
        with self.assertRaises(service.MemoryError):
            service.decide(fact, "confirm", by_user=self.user)
        with self.assertRaises(service.MemoryError):
            service.decide(fact, "retire", by_user=self.user)

    def test_context_labels_filter_facts(self):
        service.add_fact("Gilt immer.", by_user=self.user)
        service.add_fact("Nur Perculasoft.", by_user=self.user, contexts=["perculasoft"])
        service.add_fact("Nur privat.", by_user=self.user, contexts=["privat"])
        texts = {f.text for f in service.confirmed_facts(["perculasoft"])}
        self.assertEqual(texts, {"Gilt immer.", "Nur Perculasoft."})
        self.assertEqual({f.text for f in service.confirmed_facts()}, {"Gilt immer."})

    def test_empty_fact_is_refused(self):
        with self.assertRaises(service.MemoryError):
            service.add_fact("   ", by_user=self.user)


class ExperienceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")

    def log(self, action, skill="triage@1", outcome="ok", details=None):
        audit.record(
            action=action,
            on_behalf_of=self.user,
            skill=skill,
            outcome=outcome,
            details=details,
        )

    def test_experience_is_condensed_deterministically_from_the_audit_log(self):
        self.log("skills.run_finished")
        self.log("skills.run_finished", outcome="unclear")
        self.log("approvals.approved", skill="triage")
        self.log("approvals.rejected", skill="triage")
        self.log("approvals.corrected", skill="triage", details={"arguments": ["project"]})
        self.log("approvals.corrected", skill="triage", details={"arguments": ["project", "title"]})
        self.log("approvals.expired", skill="triage")
        self.log("skills.run_finished", skill="other@2", outcome="failed")
        self.assertEqual(service.condense_experience(), 2)
        triage = Experience.objects.get(skill="triage")
        self.assertEqual(
            triage.summary,
            "Letzte 90 Tage: 2 Läufe (1 ok, 1 unklar, 0 fehlgeschlagen). Vorschläge: 1 von "
            "Christian freigegeben, 0 per Regel, 1 abgelehnt, 1 verfallen. 2× vor der Freigabe "
            "korrigiert, am häufigsten: project, title.",
        )
        first = triage.summary
        service.condense_experience()
        self.assertEqual(Experience.objects.get(skill="triage").summary, first)
        self.assertIn("Erfahrung mit diesem Skill", service.prompt_section("triage"))

    def test_window_drops_old_entries_and_stale_experience(self):
        self.log("skills.run_finished")
        service.condense_experience()
        later = timezone.now() + timedelta(days=91)
        self.assertEqual(service.condense_experience(now=later), 0)
        self.assertFalse(Experience.objects.exists())

    @override_settings(JEEVES_EXPERIENCE_WINDOW_DAYS=7)
    def test_window_is_a_setting(self):
        self.log("skills.run_finished")
        service.condense_experience()
        self.assertTrue(Experience.objects.get().summary.startswith("Letzte 7 Tage"))


class MemoryNeverDecidesContract(SimpleTestCase):
    """Memory shapes judgement and tone; approvals and targets never read it (CLAUDE.md)."""

    def test_rules_and_approvals_do_not_import_memory(self):
        root = Path(__file__).resolve().parent.parent
        for package in ("rules", "approvals"):
            for path in (root / package).rglob("*.py"):
                self.assertNotIn("jeeves.memory", path.read_text(), str(path))

    def test_memory_tables_are_written_only_by_the_memory_service(self):
        root = Path(__file__).resolve().parent.parent
        for path in root.rglob("*.py"):
            if "memory" in path.parts or path.name.startswith("test"):
                continue
            text = path.read_text()
            for model in ("Fact", "Experience"):
                for verb in (".objects.create(", ".objects.update_or_create(", ".save("):
                    self.assertNotIn(f"{model}{verb}", text, str(path))
