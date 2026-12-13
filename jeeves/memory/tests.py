from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.base import ProviderError
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from . import service, similarity
from .models import Experience, Fact

KALLE_SHORT = "Kalle ist Karl Ebner und hat ebner@gdsinfo.de"
KALLE_RICH = (
    "Kalle = Karl Ebner (ebner@gdsinfo.de), nutzt TCC mit NinjaTrader 8 und eigener KE-Strategie."
)
FINDUS_A = (
    "Findus läuft auf dem Dev-Server ig-git-01 unter gunicorn/uvicorn auf Port 8003 (/opt/Findus)."
)
FINDUS_B = (
    "Findus läuft in dev auf ig-git-01 mit gunicorn + UvicornWorker "
    "(config.asgi:application, Port 8003)"
)


class TopicProvider:
    """Embeds by topic words, so paraphrases land on the same vector."""

    name = "embeddings"
    TOPICS = ("kalle", "findus", "landshut", "bello")

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def embed(self, *, model, texts):
        from jeeves.ai.providers.base import Embeddings, Usage

        self.calls += 1
        if self.error:
            raise self.error
        vectors = []
        for text in texts:
            low = text.lower()
            vec = [float(t in low) for t in self.TOPICS] + [0.001] * (1024 - len(self.TOPICS))
            vectors.append(vec)
        return Embeddings(vectors=vectors, usage=Usage(input_tokens=5), model=model)

    def complete(self, request):
        raise ProviderError("no", error_type="unsupported")


def priced():
    ModelPrice.objects.create(
        provider="embeddings",
        model="bge-m3",
        valid_from="2026-01-01",
        currency="EUR",
        input_per_mtok=0,
        output_per_mtok=0,
    )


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


class SimilarityTests(SimpleTestCase):
    def test_the_duplicates_from_the_memory_page_are_alike_by_words(self):
        self.assertGreaterEqual(similarity.word_similarity(KALLE_SHORT, KALLE_RICH), 0.8)
        self.assertGreaterEqual(similarity.word_similarity(FINDUS_A, FINDUS_B), 0.8)

    def test_different_subjects_with_the_same_frame_are_not_alike(self):
        a = "Christian bestellt Essen bei Lieferando an ca@angermeier.net"
        b = "Christian bestellt Tickets bei Ticketmaster an ca@angermeier.net"
        self.assertLess(similarity.word_similarity(a, b), 0.8)
        self.assertEqual(similarity.word_similarity("Hund heißt Bello.", "Katze heißt Mia."), 0)

    def test_richness_prefers_the_fact_that_says_more(self):
        self.assertGreater(similarity.richness(KALLE_RICH), similarity.richness(KALLE_SHORT))

    def test_newsletters_and_marketing_are_low_value(self):
        for text in (
            "Christian erhält Newsletter von Lieferando an ca@angermeier.net",
            "Christian erhält Werbemails von Kraken (Krypto-Börse) an ca@angermeier.net.",
            "Ticketmaster schickt Marketing-Mails.",
            "Lieferando verschickt Gutscheinaktionen.",
        ):
            self.assertEqual(similarity.low_value_reason(text), "newsletter", text)
        for text in ("Die Perculasoft ist ein Gewerbe in Landshut.", KALLE_RICH):
            self.assertEqual(similarity.low_value_reason(text), "", text)


class NoDuplicateFactsTests(TestCase):
    """ADR 0050: a proposal like a known fact is skipped or merged, never stored twice."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")

    def propose(self, *texts, provider=None, run="jeeves:run:1"):
        with override_provider("embeddings", provider or TopicProvider()):
            return service.propose_facts(list(texts), run_urn=run, on_behalf_of=self.user)

    def test_newsletter_facts_are_never_proposed(self):
        created = self.propose(
            "Christian erhält Newsletter von Ticketmaster an ca@angermeier.net",
            "Bello ist ein Hund.",
        )
        self.assertEqual([f.text for f in created], ["Bello ist ein Hund."])
        skipped = AuditEntry.objects.get(action="memory.fact_skipped")
        self.assertEqual(skipped.details["reason"], "low_value")

    def test_a_poorer_version_of_a_confirmed_fact_is_skipped(self):
        fact = service.add_fact(KALLE_RICH, by_user=self.user)
        self.assertEqual(self.propose(KALLE_SHORT), [])
        entry = AuditEntry.objects.get(action="memory.fact_skipped")
        self.assertEqual(entry.details["similar_to"], str(fact.urn))
        self.assertEqual(Fact.objects.count(), 1)

    def test_a_richer_version_of_a_pending_proposal_replaces_its_text(self):
        [first] = self.propose(KALLE_SHORT)
        [merged] = self.propose(KALLE_RICH, run="jeeves:run:2")
        self.assertEqual(merged.pk, first.pk)
        first.refresh_from_db()
        self.assertEqual((first.text, first.status), (KALLE_RICH, Fact.Status.PROPOSED))
        self.assertEqual(Fact.objects.count(), 1)
        self.assertTrue(AuditEntry.objects.filter(action="memory.fact_merged").exists())

    def test_two_alike_facts_in_one_run_become_one_proposal(self):
        created = self.propose(FINDUS_A, FINDUS_B)
        self.assertEqual(len({f.pk for f in created}), 1)
        self.assertEqual(Fact.objects.count(), 1)

    def test_a_rejected_fact_is_not_proposed_again_even_if_richer(self):
        [fact] = self.propose(KALLE_SHORT)
        service.decide(fact, "reject", by_user=self.user)
        self.assertEqual(self.propose(KALLE_RICH, run="jeeves:run:2"), [])

    def test_a_richer_version_of_a_confirmed_fact_retires_it_only_when_confirmed(self):
        old = service.add_fact(KALLE_SHORT, by_user=self.user)
        [new] = self.propose(KALLE_RICH)
        self.assertEqual((new.status, new.supersedes_id), (Fact.Status.PROPOSED, old.pk))
        old.refresh_from_db()
        self.assertEqual(old.status, Fact.Status.CONFIRMED)
        service.decide(new, "confirm", by_user=self.user)
        old.refresh_from_db()
        self.assertEqual(old.status, Fact.Status.RETIRED)
        retired = AuditEntry.objects.get(action="memory.fact_retired")
        self.assertEqual(retired.details["superseded_by"], str(new.urn))
        self.assertEqual([f.text for f in service.confirmed_facts()], [KALLE_RICH])

    def test_rejecting_the_richer_version_keeps_the_confirmed_fact(self):
        old = service.add_fact(KALLE_SHORT, by_user=self.user)
        [new] = self.propose(KALLE_RICH)
        service.decide(new, "reject", by_user=self.user)
        old.refresh_from_db()
        self.assertEqual(old.status, Fact.Status.CONFIRMED)

    def test_embeddings_catch_paraphrases_that_share_few_words(self):
        priced()
        provider = TopicProvider()
        [first] = self.propose("Bello ist der Hund.", provider=provider)
        self.assertEqual(first.embedding_model, "bge-m3")
        self.assertEqual(self.propose("Bello: Hund", provider=provider), [])
        self.assertEqual(provider.calls, 2)

    def test_without_the_embedding_host_words_decide(self):
        priced()
        down = TopicProvider(error=ProviderError("down", error_type="unavailable"))
        [first] = self.propose(KALLE_SHORT, provider=down)
        self.assertIsNone(first.embedding)
        self.assertEqual(self.propose(KALLE_SHORT + ".", provider=down), [])

    def test_a_retired_fact_may_come_back(self):
        fact = service.add_fact(KALLE_SHORT, by_user=self.user)
        service.decide(fact, "retire", by_user=self.user)
        self.assertEqual(len(self.propose(KALLE_SHORT)), 1)

    def test_pending_facts_are_embedded_later_in_one_batch(self):
        priced()
        for i in range(10):
            service.add_fact(f"Fakt Nummer {i}", by_user=self.user)
        provider = TopicProvider()
        with override_provider("embeddings", provider):
            self.assertEqual(service.embed_pending_facts(), service.EMBED_BATCH)
            self.assertEqual(service.embed_pending_facts(), 2)
            self.assertEqual(service.embed_pending_facts(), 0)
        self.assertEqual(provider.calls, 2)

    def test_similar_facts_are_pointed_out_without_a_model_call(self):
        a = service.add_fact(FINDUS_A, by_user=self.user)
        b = service.add_fact(FINDUS_B, by_user=self.user)
        c = service.add_fact("Bello ist ein Hund.", by_user=self.user)
        provider = TopicProvider()
        with override_provider("embeddings", provider):
            similar = service.similar_facts()
        self.assertEqual(provider.calls, 0)
        self.assertEqual([f.pk for f in similar[a.pk]], [b.pk])
        self.assertEqual([f.pk for f in similar[b.pk]], [a.pk])
        self.assertNotIn(c.pk, similar)
        self.assertEqual(Fact.objects.filter(status=Fact.Status.CONFIRMED).count(), 3)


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


class ConfirmedFactsChangeOnlyByAPersonContract(TestCase):
    """No fact is deleted and no confirmed fact changed without a person's click (ADR 0050)."""

    def test_proposals_never_touch_a_confirmed_fact(self):
        user = get_user_model().objects.create_user("christian")
        fact = service.add_fact(KALLE_SHORT, by_user=user)
        with override_provider("embeddings", TopicProvider()):
            service.propose_facts(
                [KALLE_RICH, KALLE_SHORT], run_urn="jeeves:run:1", on_behalf_of=user
            )
        fact.refresh_from_db()
        self.assertEqual((fact.text, fact.status), (KALLE_SHORT, Fact.Status.CONFIRMED))

    def test_the_memory_service_never_deletes_facts(self):
        text = (Path(__file__).resolve().parent / "service.py").read_text()
        for line in text.splitlines():
            if "Fact" in line:
                self.assertNotIn(".delete(", line)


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
