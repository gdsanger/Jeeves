"""Advertising, spam and routine notices stay out of the context (ADR 0072)."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from jeeves.ai.models import ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.context.tests import VectorProvider
from jeeves.orchestration import jobs, noise
from jeeves.orchestration.models import Task
from jeeves.skills.definition import load
from jeeves.skills.models import SkillRun

TASK = "jeeves:task:41"
NEWSLETTER = {"kind": "newsletter", "summary": "Werbung.", "action_hint": "", "routine": False}
ROUTINE = {"kind": "info", "summary": "Block gefunden.", "action_hint": "", "routine": True}
ADVISORY = {"kind": "info", "summary": "Sicherheitshinweis.", "action_hint": "", "routine": False}


class NoiseTestCase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        ModelPrice.objects.create(
            provider="embeddings",
            model="bge-m3",
            valid_from="2026-01-01",
            currency="EUR",
            input_per_mtok=0,
            output_per_mtok=0,
        )
        conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        self.mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.org", contexts=["privat"]
        )

    def mail(self, subject, text, *, embed=True):
        mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id=subject,
            subject=subject,
            sender="news@example.org",
            status=MailMessage.Status.INGESTED,
        )
        with override_provider("embeddings", VectorProvider()):
            context.index_text(str(mail.urn), kind="mail", title=subject, text=text, embed=embed)
        return mail

    def triage(self, mail, result, *, task_urn=TASK, status=SkillRun.Status.OK):
        return SkillRun.objects.create(
            skill="triage-mail",
            status=status,
            inputs={"mail_urn": str(mail.urn)},
            result=result,
            task_urn=task_urn,
            on_behalf_of=self.user,
        )

    def source(self, mail):
        return Source.objects.get(urn=str(mail.urn))

    def search(self, query):
        with override_provider("embeddings", VectorProvider()):
            return [h.source_urn for h in context.search(query)]


class ExclusionRuleTests(TestCase):
    def test_what_the_triage_result_hides(self):
        self.assertEqual(noise.exclusion_of(NEWSLETTER), "newsletter")
        self.assertEqual(noise.exclusion_of({"kind": "spam"}), "spam")
        self.assertEqual(noise.exclusion_of(ROUTINE), "routine")

    def test_when_in_doubt_the_mail_stays(self):
        self.assertEqual(noise.exclusion_of(ADVISORY), "")
        # An older triage run without the field, a routine flag on another kind, no result.
        self.assertEqual(noise.exclusion_of({"kind": "info"}), "")
        self.assertEqual(noise.exclusion_of({"kind": "invoice", "routine": True}), "")
        self.assertEqual(noise.exclusion_of({"kind": "info", "routine": "yes"}), "")
        self.assertEqual(noise.exclusion_of(None), "")

    def test_the_triage_declares_routine(self):
        skill = load("triage-mail")
        self.assertEqual(skill.result_schema["properties"]["routine"], {"type": "boolean"})
        self.assertIn("routine", skill.result_schema["required"])


class SweepTests(NoiseTestCase):
    def test_advertising_is_hidden_but_stays_readable(self):
        mail = self.mail("Letzte Chance", "Rechnung sparen: Geschenke mit Rabatt bei Hetzner.")
        self.triage(mail, NEWSLETTER)
        self.assertEqual(noise.sweep(task_urn=TASK), 1)
        source = self.source(mail)
        self.assertEqual((source.status, source.excluded_as), ("excluded", "newsletter"))
        self.assertIsNotNone(source.excluded_at)
        self.assertFalse(source.chunks.filter(embedding__isnull=False).exists())
        self.assertEqual(self.search("Hetzner Rechnung"), [])
        # The butler's later steps and "Falsch eingeordnet?" still read the mail.
        self.assertIn("Geschenke", context.text_for(str(mail.urn)))
        self.assertIn("Geschenke", context.full_text(str(mail.urn)))
        self.assertTrue(
            AuditEntry.objects.filter(
                action="context.source_excluded", object_urn=str(mail.urn)
            ).exists()
        )

    def test_routine_notice_is_hidden_advisory_stays(self):
        block = self.mail("Bitcoin Block Mined", "Rechnung: Block 207 gefunden.")
        advisory = self.mail("Security Advisory", "Rechnung: Sicherheitslücke bei Hetzner.")
        self.triage(block, ROUTINE)
        self.triage(advisory, ADVISORY)
        noise.sweep(task_urn=TASK)
        self.assertEqual(self.source(block).excluded_as, "routine")
        self.assertEqual(self.source(advisory).status, "indexed")
        self.assertEqual(self.search("Hetzner Rechnung"), [str(advisory.urn)])

    def test_an_unclear_triage_hides_nothing(self):
        mail = self.mail("Kennst du Helga?", "Hallo")
        self.triage(mail, {"kind": "spam"}, status=SkillRun.Status.UNCLEAR)
        self.assertEqual(noise.sweep(task_urn=TASK), 0)
        self.assertEqual(self.source(mail).status, "indexed")

    def test_sweep_of_a_task_only_reads_its_own_triage(self):
        mine = self.mail("Werbung A", "Rabatt")
        other = self.mail("Werbung B", "Rabatt")
        self.triage(mine, NEWSLETTER)
        self.triage(other, NEWSLETTER, task_urn="jeeves:task:99")
        noise.sweep(task_urn=TASK)
        self.assertEqual(self.source(mine).status, "excluded")
        self.assertEqual(self.source(other).status, "indexed")

    def test_the_latest_triage_wins(self):
        mail = self.mail("Bestellbestätigung", "Danke für die Bestellung")
        self.triage(mail, NEWSLETTER, task_urn="")
        self.triage(mail, ADVISORY, task_urn="")
        self.assertEqual(noise.sweep(), 0)
        self.assertEqual(self.source(mail).status, "indexed")

    def test_sweep_twice_hides_once(self):
        mail = self.mail("Werbung", "Rabatt")
        self.triage(mail, NEWSLETTER)
        self.assertEqual(noise.sweep(), 1)
        self.assertEqual(noise.sweep(), 0)
        self.assertEqual(AuditEntry.objects.filter(action="context.source_excluded").count(), 1)

    def test_a_removed_source_stays_removed(self):
        mail = self.mail("Werbung", "Rabatt")
        context.remove_from_index(str(mail.urn))
        self.triage(mail, NEWSLETTER)
        self.assertEqual(noise.sweep(), 0)
        self.assertEqual(self.source(mail).status, "removed")

    def test_backlog_command(self):
        mail = self.mail("Werbung", "Rabatt")
        self.triage(mail, NEWSLETTER, task_urn="")
        call_command("exclude_noise", stdout=mock.MagicMock())
        self.assertEqual(self.source(mail).status, "excluded")

    def test_a_reclassified_mail_is_not_hidden(self):
        mail = self.mail("Rechnung oder Werbung?", "Rabatt")
        self.triage(mail, NEWSLETTER, task_urn="")
        Task.objects.create(
            kind=Task.Kind.SKILL,
            name="mail-to-kigis-invoice",
            origin=Task.Origin.USER,
            origin_urn=str(mail.urn),
            status=Task.Status.QUEUED,
            on_behalf_of=self.user,
        )
        self.assertEqual(noise.sweep(), 0)


class HiddenSourceTests(NoiseTestCase):
    def test_reindex_never_embeds_a_hidden_source(self):
        mail = self.mail("Werbung", "Rechnung Rabatt", embed=False)
        self.triage(mail, NEWSLETTER)
        noise.sweep(task_urn=TASK)
        provider = VectorProvider()
        with override_provider("embeddings", provider):
            context.reindex_pending(budget_seconds=5)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(self.source(mail).status, "excluded")

    def test_indexing_again_keeps_it_hidden_without_embeddings(self):
        mail = self.mail("Werbung", "Rabatt")
        self.triage(mail, NEWSLETTER)
        noise.sweep(task_urn=TASK)
        provider = VectorProvider()
        with override_provider("embeddings", provider):
            context.index_text(str(mail.urn), kind="mail", title="Werbung", text="Neuer Rabatt")
        source = self.source(mail)
        self.assertEqual((source.status, source.excluded_as), ("excluded", "newsletter"))
        self.assertEqual(provider.calls, 0)
        self.assertIn("Neuer Rabatt", context.text_for(str(mail.urn)))

    def test_the_list_shows_hidden_sources_only_on_request(self):
        hidden, kept = self.mail("Werbung", "Rabatt"), self.mail("Rechnung", "Hetzner")
        self.triage(hidden, NEWSLETTER)
        noise.sweep(task_urn=TASK)
        self.assertEqual([s.urn for s in context.sources()], [str(kept.urn)])
        self.assertEqual([s.urn for s in context.sources(excluded=True)], [str(hidden.urn)])

    def test_keeping_brings_it_back_for_good(self):
        mail = self.mail("Bitcoin Block Mined", "Rechnung Hetzner")
        self.triage(mail, ROUTINE)
        noise.sweep(task_urn=TASK)
        self.assertTrue(noise.keep(str(mail.urn), by_user=self.user))
        source = self.source(mail)
        self.assertEqual((source.status, source.excluded_as), ("keywords", ""))
        self.assertIsNotNone(source.kept_at)
        with override_provider("embeddings", VectorProvider()):
            context.reindex_pending(budget_seconds=5)
        self.assertEqual(self.source(mail).status, "indexed")
        self.assertEqual(noise.sweep(), 0)
        self.assertEqual(self.search("Hetzner Rechnung"), [str(mail.urn)])
        self.assertTrue(AuditEntry.objects.filter(action="context.source_kept").exists())

    def test_keep_on_the_source_page(self):
        mail = self.mail("Werbung", "Rabatt")
        self.triage(mail, NEWSLETTER)
        noise.sweep(task_urn=TASK)
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:source", args=[str(mail.urn)]))
        self.assertContains(page, "als Werbung ausgeblendet")
        listing = self.client.get(reverse("web:context"), {"ausgeblendet": "1"})
        self.assertContains(listing, "Werbung")
        response = self.client.post(reverse("web:source_action", args=[str(mail.urn), "behalten"]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.source(mail).status, "keywords")


class ButlerStepSweepsTests(NoiseTestCase):
    def test_every_agent_step_sweeps_its_task(self):
        run = mock.MagicMock(task_urn=TASK, phase="step")
        task = mock.MagicMock(status=Task.Status.RUNNING, autonomous=False)
        with (
            mock.patch.object(jobs.AgentRun.objects, "filter") as runs,
            mock.patch.object(jobs.Task.objects, "get", return_value=task),
            mock.patch.object(jobs.agents, "run_step", return_value=run),
            mock.patch.object(jobs, "_after_agent_job"),
            mock.patch.object(jobs.noise, "sweep") as sweep,
        ):
            runs.return_value.first.return_value = run
            jobs.agent_step(1)
        sweep.assert_called_once_with(task_urn=TASK)


class HiddenMailNeverASearchHitContract(NoiseTestCase):
    """ADR 0072: a hidden mail is never returned by a search, whoever searches."""

    def test_search_inside_a_matter_skips_it_too(self):
        mail = self.mail("Werbung", "Rechnung Hetzner")
        self.triage(mail, NEWSLETTER)
        noise.sweep(task_urn=TASK)
        with override_provider("embeddings", VectorProvider()):
            hits = context.search("Hetzner", urns=[str(mail.urn)])
            grouped = context.search_sources("Hetzner")
        self.assertEqual(hits, [])
        self.assertEqual(grouped, [])
