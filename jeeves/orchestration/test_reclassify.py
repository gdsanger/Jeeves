"""Correcting a wrongly sorted mail (ADR 0060)."""

from __future__ import annotations

import tempfile

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.context import service as context
from jeeves.memory import service as memory
from jeeves.memory.models import Fact
from jeeves.orchestration import reclassify
from jeeves.orchestration.models import Task
from jeeves.orchestration.service import OfferError
from jeeves.skills.definition import lint_offer
from jeeves.skills.models import SkillRun
from jeeves.storage.service import store

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class ReclassifyTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        storage.enable()
        self.addCleanup(storage.disable)
        self.user = get_user_model().objects.create_user("christian", password="pw")
        conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        self.mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.org", contexts=["perculasoft"]
        )
        self.receipt, _new = store(
            ContentFile(b"%PDF-1.4 receipt", name="github-receipt.pdf"), uploaded_by=self.user
        )
        self.mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="m1",
            subject="[GitHub] Payment Receipt for GDS-Crypto-SERVICES",
            sender="noreply@github.com",
            status=MailMessage.Status.INGESTED,
            attachments=[{"urn": str(self.receipt.urn), "name": "github-receipt.pdf"}],
        )
        self.mail_urn = str(self.mail.urn)
        self.mark = self.proposal("mark-mail", {"mail_urn": self.mail_urn, "kind": "info"})

    def proposal(self, skill, inputs, status=Proposal.Status.EXECUTED, category="A"):
        run = SkillRun.objects.create(
            skill=skill, status=SkillRun.Status.OK, inputs=inputs, on_behalf_of=self.user
        )
        return Proposal.objects.create(
            skill=skill,
            run_urn=str(run.urn),
            category=category,
            status=status,
            title="GitHub-Zahlungsbeleg",
            fingerprint="f",
            contexts=["perculasoft"],
            on_behalf_of=self.user,
        )

    def keys(self, proposal):
        return [o.key for o in reclassify.options(proposal)]

    def test_an_executed_category_a_proposal_offers_mail_and_attachment_skills(self):
        keys = self.keys(self.mark)
        self.assertIn("mail:mail-to-agira-issue", keys)
        self.assertIn("mail:mail-reply-draft", keys)
        self.assertIn(f"upload:{self.receipt.pk}:incoming-invoice-to-kigis", keys)
        self.assertIn(f"upload:{self.receipt.pk}:receipt-to-moneyplan-expense", keys)
        # Only declared skills: never the triage or the butler's other steps.
        self.assertNotIn("mail:triage-mail", keys)
        self.assertNotIn("mail:mark-mail", keys)

    def test_a_proposal_without_a_mail_offers_nothing(self):
        other = self.proposal("source-letter", {"source_urn": "outline:document:x"})
        self.assertEqual(reclassify.options(other), [])
        self.assertEqual(reclassify.suggested_fact(other), "")

    def test_the_agent_proposal_finds_its_mail_through_the_event(self):
        agent_run = AgentRun.objects.create(
            agent="mail-butler",
            status=AgentRun.Status.OK,
            phase=AgentRun.Phase.DONE,
            inputs={"event": {"type": "mail.received", "object_urn": self.mail_urn}},
            task_urn="jeeves:task:1",
            on_behalf_of=self.user,
        )
        proposal = Proposal.objects.create(
            skill="mail-butler",
            run_urn=str(agent_run.urn),
            category="C",
            status=Proposal.Status.DISMISSED,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        self.assertEqual(reclassify.mail_of(proposal), self.mail)

    def test_choosing_the_incoming_invoice_runs_it_on_the_attachment_and_relabels(self):
        key = f"upload:{self.receipt.pk}:incoming-invoice-to-kigis"
        outcome = reclassify.reclassify(self.mark, key, by_user=self.user)
        task = outcome.task
        self.assertEqual(task.name, "incoming-invoice-to-kigis")
        self.assertEqual(task.origin, Task.Origin.USER)
        self.assertEqual(task.origin_urn, self.mail_urn)
        # Inputs built by code from the stored attachment.
        self.assertEqual(task.inputs["upload_urn"], str(self.receipt.urn))
        self.assertEqual(task.inputs["filename"], "github-receipt.pdf")
        self.assertEqual(task.contexts, ["perculasoft"])
        # The Outlook label is corrected by mark-mail, with normal rules.
        self.assertEqual(outcome.marked.name, "mark-mail")
        self.assertEqual(
            outcome.marked.inputs,
            {"mail_urn": self.mail_urn, "kind": "reclassified", "proposed": True},
        )
        # What already ran stays as it is.
        self.mark.refresh_from_db()
        self.assertEqual(self.mark.status, Proposal.Status.EXECUTED)
        entry = AuditEntry.objects.get(action="orchestration.proposal_reclassified")
        self.assertEqual(entry.details["skill"], "incoming-invoice-to-kigis")
        self.assertEqual(entry.object_urn, str(self.mark.urn))

    def test_an_open_proposal_is_closed_with_a_note(self):
        pending = self.proposal(
            "mail-to-kigis-task",
            {"mail_urn": self.mail_urn},
            status=Proposal.Status.PENDING,
            category="C",
        )
        reclassify.reclassify(pending, "mail:mail-to-agira-issue", by_user=self.user)
        pending.refresh_from_db()
        self.assertEqual(pending.status, Proposal.Status.REJECTED)
        self.assertIn("Als Issue nach Agira", pending.decision_note)

    def test_the_kept_sentence_is_a_confirmed_fact_that_reaches_the_triage(self):
        key = f"upload:{self.receipt.pk}:incoming-invoice-to-kigis"
        text = reclassify.suggested_fact(self.mark)
        self.assertIn("noreply@github.com", text)
        self.assertIn("„info“", text)
        self.assertIn(reclassify.CHOICE, text)
        outcome = reclassify.reclassify(self.mark, key, by_user=self.user, remember=text)
        fact = outcome.fact
        self.assertEqual(fact.status, Fact.Status.CONFIRMED)
        self.assertEqual(fact.origin, Fact.Origin.USER)
        self.assertIn("„Als Eingangsrechnung nach KiGis“", fact.text)
        self.assertNotIn(reclassify.CHOICE, fact.text)
        self.assertIn(fact.text, memory.prompt_section("triage-mail", ["perculasoft"]))

    def test_without_a_sentence_nothing_is_remembered(self):
        reclassify.reclassify(self.mark, "mail:mail-to-agira-issue", by_user=self.user)
        self.assertFalse(Fact.objects.exists())

    def test_the_labels_a_person_set_on_the_mail_win(self):
        context.index_text(self.mail_urn, kind="mail", title="m", text="x", embed=False)
        context.set_contexts(self.mail_urn, ["privat"])
        outcome = reclassify.reclassify(self.mark, "mail:mail-to-agira-issue", by_user=self.user)
        self.assertEqual(outcome.task.contexts, ["privat"])

    def test_no_relabel_for_a_mail_that_was_never_marked(self):
        task_proposal = self.proposal("mail-to-kigis-task", {"mail_urn": self.mail_urn})
        SkillRun.objects.filter(skill="mark-mail").delete()
        outcome = reclassify.reclassify(
            task_proposal, "mail:mail-to-agira-issue", by_user=self.user
        )
        self.assertIsNone(outcome.marked)

    def test_the_same_skill_does_not_run_twice_at_once(self):
        reclassify.reclassify(self.mark, "mail:mail-to-agira-issue", by_user=self.user)
        with self.assertRaises(OfferError) as ctx:
            reclassify.reclassify(self.mark, "mail:mail-to-agira-issue", by_user=self.user)
        self.assertEqual(ctx.exception.reason, "mail_running")

    def test_an_option_that_is_not_offered_is_refused(self):
        for key in ("mail:mark-mail", "mail:triage-mail", "upload:999:incoming-invoice-to-kigis"):
            with self.assertRaises(OfferError):
                reclassify.reclassify(self.mark, key, by_user=self.user)
        self.assertFalse(Task.objects.exists())

    def test_an_attachment_of_someone_else_is_not_offered(self):
        stranger = get_user_model().objects.create_user("fremd")
        foreign, _new = store(ContentFile(b"%PDF-1.4 other", name="x.pdf"), uploaded_by=stranger)
        self.mail.attachments = [{"urn": str(foreign.urn), "name": "x.pdf"}]
        self.mail.save()
        self.assertFalse([k for k in self.keys(self.mark) if k.startswith("upload:")])

    def test_the_page_shows_the_correction_and_the_click_starts_it(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[self.mark.pk]))
        self.assertContains(page, "Falsch eingeordnet?")
        self.assertContains(page, "Als Eingangsrechnung nach KiGis")
        response = self.client.post(
            reverse("web:proposal_reclassify", args=[self.mark.pk]),
            {
                "option": f"upload:{self.receipt.pk}:incoming-invoice-to-kigis",
                "learn": "1",
                "remember": "GitHub-Belege sind Eingangsrechnungen der Perculasoft.",
            },
        )
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
        self.assertTrue(Task.objects.filter(name="incoming-invoice-to-kigis").exists())
        self.assertTrue(Fact.objects.filter(text__startswith="GitHub-Belege").exists())

    def test_without_the_tick_the_text_is_not_kept(self):
        self.client.force_login(self.user)
        self.client.post(
            reverse("web:proposal_reclassify", args=[self.mark.pk]),
            {"option": "mail:mail-to-agira-issue", "remember": "Etwas"},
        )
        self.assertFalse(Fact.objects.exists())

    def test_someone_elses_proposal_is_not_found(self):
        stranger = get_user_model().objects.create_user("fremd", password="pw")
        self.client.force_login(stranger)
        response = self.client.post(
            reverse("web:proposal_reclassify", args=[self.mark.pk]),
            {"option": "mail:mail-to-agira-issue"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Task.objects.exists())


class MailOfferLintTests(SimpleTestCase):
    def meta(self, **schema):
        return {
            "category": "C",
            "model": {"provider": "fake", "model": "m"},
            "label": "Etwas",
            "suggest_for": ["mail"],
            "input_schema": {"type": "object", **schema},
            "result_schema": {"type": "object"},
        }

    def problems(self, meta):
        problems = []
        lint_offer(meta, problems)
        return problems

    def test_a_mail_skill_must_accept_mail_urn_and_require_nothing_else(self):
        ok = self.meta(properties={"mail_urn": {"type": "string"}}, required=["mail_urn"])
        missing = self.meta(properties={"x": {"type": "string"}})
        extra = self.meta(
            properties={"mail_urn": {"type": "string"}, "to": {"type": "string"}},
            required=["mail_urn", "to"],
        )
        self.assertFalse([p for p in self.problems(ok) if "mail" in p])
        self.assertTrue([p for p in self.problems(missing) if "mails" in p])
        self.assertTrue([p for p in self.problems(extra) if "mails" in p])
