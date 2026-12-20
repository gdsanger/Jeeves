"""Writing from a matter: a mail sent after approval, a letter as Word (ADR 0108)."""

from __future__ import annotations

import io
from unittest import mock

from django.urls import reverse
from docx import Document

from jeeves.approvals.models import Proposal
from jeeves.connections.models import SentMail, Tool
from jeeves.documents.models import Brand
from jeeves.orchestration import jobs, matter_writing, matters, office, outgoing_mail
from jeeves.orchestration.models import Task
from jeeves.orchestration.service import OfferError
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun

from .test_outgoing_mail import Base


@mock.patch("jeeves.orchestration.service.async_task")
class MatterWritingTests(Base):
    def setUp(self):
        super().setUp()
        self.matter = matters.create("Verrechnung Gotschall", by_user=self.user, contexts=["gds"])
        self.incoming = self.mail(
            mailbox=self.gds,
            sender="Gotschall@Kunde.example",
            conversation_id="conv-1",
            subject="Abrechnung März",
        )
        matters.attach(self.matter, str(self.incoming.urn), by_user=self.user)
        SentMail.objects.create(
            mailbox=self.gds,
            graph_id="s1",
            conversation_id="conv-1",
            recipient="buchhaltung@kunde.example",
            recipient_name="Buchhaltung Kunde",
            to_count=1,
        )
        SentMail.objects.create(
            mailbox=self.gds,
            graph_id="s2",
            conversation_id="other",
            recipient="fremd@example.org",
            to_count=1,
        )

    def run_of(self, task, result, status=SkillRun.Status.OK):
        return SkillRun.objects.create(
            skill=task.name,
            task_urn=str(task.urn),
            status=status,
            on_behalf_of=self.user,
            inputs=task.inputs,
            result=result,
        )

    # What the form offers ---------------------------------------------------------------

    def test_recipients_come_from_the_matters_own_mails_never_own_mailboxes(self, _async):
        own = self.mail(mailbox=self.gds, graph_id="m2", sender="ca@gds.example")
        matters.attach(self.matter, str(own.urn), by_user=self.user)
        self.assertEqual(
            matter_writing.recipient_candidates(self.matter),
            [
                {"address": "buchhaltung@kunde.example", "name": "Buchhaltung Kunde"},
                {"address": "gotschall@kunde.example", "name": ""},
            ],
        )

    def test_mailbox_and_sender_are_preselected_from_the_labels(self, _async):
        self.assertEqual(matter_writing.suggested_mailbox(self.matter), self.gds)
        self.assertEqual(matter_writing.suggested_sender(self.matter), "gds")
        other = matters.create("Ohne Etikett", by_user=self.user)
        self.assertIsNone(matter_writing.suggested_mailbox(other))
        self.assertEqual(matter_writing.suggested_sender(other), "")

    # Mail -----------------------------------------------------------------------------------

    def test_new_mail_runs_the_skill_then_code_proposes_the_send(self, _async):
        task = matter_writing.write_mail(
            self.matter,
            mailbox=self.private,
            to="Neu@Example.org",
            to_name="Frau Neu",
            hint="Termin bestätigen",
            by_user=self.user,
        )
        self.assertEqual(task.name, "matter-mail")
        self.assertEqual(task.followup, Task.Followup.MATTER_MAIL)
        self.assertEqual(task.origin_urn, str(self.matter.urn))
        self.assertEqual(
            task.inputs,
            {
                "matter_urn": str(self.matter.urn),
                "title": "Verrechnung Gotschall",
                "mailbox_urn": str(self.private.urn),
                "to": "neu@example.org",
                "to_name": "Frau Neu",
                "hint": "Termin bestätigen",
            },
        )
        # The model wrote subject and text; it cannot name a recipient or a mailbox.
        run = self.run_of(task, {"subject": "Termin", "text": "Guten Tag Frau Neu,\n\nja."})
        urn = matter_writing.apply_mail(task, run)
        proposal = Proposal.objects.get()
        self.assertEqual(urn, str(proposal.urn))
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.run_urn, str(run.urn))
        action = proposal.actions[0]
        self.assertEqual(action["tool"], "send_mail")
        self.assertEqual(action["arguments"]["to"], "neu@example.org")
        self.assertEqual(action["arguments"]["mailbox_urn"], str(self.private.urn))
        self.assertEqual(action["arguments"]["subject"], "Termin")
        self.assertIn("Am Vorgang geschrieben", proposal.summary)
        run.refresh_from_db()
        self.assertEqual(run.proposal_urn, str(proposal.urn))
        # The matter's timeline links the proposal.
        row = matters.results(self.matter)[0]
        self.assertEqual(row["label"], "Mail schreiben")
        self.assertEqual(row["proposal"], proposal)

    def test_reply_goes_to_the_mails_sender_from_its_mailbox(self, _async):
        task = matter_writing.write_mail(
            self.matter, reply_to=str(self.incoming.urn), by_user=self.user
        )
        self.assertNotIn("to", task.inputs)
        self.assertNotIn("mailbox_urn", task.inputs)
        run = self.run_of(task, {"subject": "ignoriert", "text": "Hallo,\n\nerledigt."})
        matter_writing.apply_mail(task, run)
        action = Proposal.objects.get().actions[0]
        self.assertEqual(action["tool"], "reply_to_mail")
        self.assertEqual(action["arguments"]["mail_urn"], str(self.incoming.urn))
        self.assertEqual(action["connection"], "m365gds")
        self.assertEqual(action["shown"]["to"].lower(), "gotschall@kunde.example")

    def test_reply_only_to_a_mail_of_the_matter(self, _async):
        stranger = self.mail(graph_id="m9")
        with self.assertRaises(matter_writing.WritingError) as refused:
            matter_writing.write_mail(self.matter, reply_to=str(stranger.urn), by_user=self.user)
        self.assertEqual(refused.exception.reason, "mail")

    def test_new_mail_needs_an_active_mailbox_and_a_valid_recipient(self, _async):
        with self.assertRaises(matter_writing.WritingError) as no_box:
            matter_writing.write_mail(self.matter, to="a@example.org", by_user=self.user)
        self.assertEqual(no_box.exception.reason, "mailbox")
        with self.assertRaises(matter_writing.WritingError) as bad:
            matter_writing.write_mail(
                self.matter, mailbox=self.gds, to="kein-empfaenger", by_user=self.user
            )
        self.assertEqual(bad.exception.reason, "recipient")
        self.assertFalse(Task.objects.exists())

    def test_one_run_at_a_time(self, _async):
        matter_writing.write_mail(
            self.matter, mailbox=self.gds, to="a@example.org", by_user=self.user
        )
        with self.assertRaises(matter_writing.WritingError) as running:
            matter_writing.write_mail(
                self.matter, mailbox=self.gds, to="b@example.org", by_user=self.user
            )
        self.assertEqual(running.exception.reason, "running")

    def test_unclear_run_proposes_no_send(self, _async):
        task = matter_writing.write_mail(
            self.matter, mailbox=self.gds, to="a@example.org", by_user=self.user
        )
        run = self.run_of(task, None, status=SkillRun.Status.UNCLEAR)
        self.assertEqual(matter_writing.apply_mail(task, run), "")
        self.assertFalse(Proposal.objects.filter(skill=outgoing_mail.SKILL).exists())

    def test_missing_send_tool_is_kept_on_the_run(self, _async):
        Tool.objects.filter(connection=self.gds_conn, name="send_mail").delete()
        task = matter_writing.write_mail(
            self.matter, mailbox=self.gds, to="a@example.org", by_user=self.user
        )
        run = self.run_of(task, {"subject": "x", "text": "y"})
        self.assertEqual(matter_writing.apply_mail(task, run), "")
        run.refresh_from_db()
        self.assertEqual(run.error_type, "mail_unknown_tool")
        self.assertEqual(matters.results(self.matter)[0]["mail_problem"], "unknown_tool")

    def test_the_job_applies_the_mail_after_the_run(self, _async):
        task = matter_writing.write_mail(
            self.matter, mailbox=self.gds, to="a@example.org", by_user=self.user
        )

        def fake_run(name, inputs, **kw):
            return self.run_of(task, {"subject": "Stand", "text": "Hallo,\n\nStand."})

        with mock.patch.object(jobs, "run_skill", side_effect=fake_run):
            jobs.run_task(task.pk)
        self.assertEqual(Proposal.objects.get().actions[0]["arguments"]["to"], "a@example.org")

    # Letter ---------------------------------------------------------------------------------

    def test_letter_as_word_in_the_senders_brand(self, _async):
        Brand.objects.create(
            label="gds", name="GDS mbH", sender="GDS mbH\nWeg 1\n84000 Landshut", signature="CA"
        )
        task = matter_writing.write_letter(
            self.matter, sender="gds", addressee="Kunde GmbH", hint="Mahnung", by_user=self.user
        )
        self.assertEqual(task.inputs["sender"], "gds")
        self.assertEqual(task.inputs["addressee"], "Kunde GmbH")
        self.assertEqual(task.followup, "")
        run = self.run_of(
            task,
            {"recipient": "Kunde GmbH\nStraße 2\n80000 München", "subject": "Mahnung", "text": "T"},
        )
        filename, content = office.matter_letter_word(self.matter, run.pk)
        self.assertTrue(filename.startswith("brief-"))
        text = "\n".join(p.text for p in Document(io.BytesIO(content)).paragraphs)
        self.assertIn("Mahnung", text)
        self.assertEqual(Document(io.BytesIO(content)).paragraphs[-1].text, "CA")
        row = matters.results(self.matter)[0]
        self.assertTrue(row["letter"])
        self.assertEqual(row["subject"], "Mahnung")

    def test_letter_of_another_matter_is_refused(self, _async):
        task = matter_writing.write_letter(self.matter, sender="privat", by_user=self.user)
        run = self.run_of(task, {"recipient": "", "subject": "x", "text": "y"})
        other = matters.create("Anderer", by_user=self.user)
        with self.assertRaises(OfferError) as refused:
            office.matter_letter_word(other, run.pk)
        self.assertEqual(refused.exception.reason, "run")

    def test_letter_needs_a_known_sender(self, _async):
        with self.assertRaises(matter_writing.WritingError) as refused:
            matter_writing.write_letter(self.matter, sender="isartec", by_user=self.user)
        self.assertEqual(refused.exception.reason, "sender")

    def test_writing_skills_write_nothing(self, _async):
        # The send is a proposal built by code from the person's pick (ADR 0108).
        for name in matter_writing.SKILLS:
            skill = load_skill(name)
            self.assertFalse(skill.actions, name)
            self.assertNotIn("matter", skill.suggest_for, name)

    # Page -----------------------------------------------------------------------------------

    def test_page_offers_writing_and_starts_runs(self, _async):
        self.client.force_login(self.user)
        url = reverse("web:matter", args=[self.matter.pk])
        page = self.client.get(url)
        self.assertContains(page, 'id="schreiben"')
        self.assertContains(page, "gotschall@kunde.example")
        action = reverse("web:matter_action", args=[self.matter.pk, "mail"])
        missing = self.client.post(action, {"mailbox": str(self.gds.pk)})
        self.assertEqual(missing.status_code, 400)
        self.client.post(
            action,
            {"mailbox": str(self.gds.pk), "recipient": "gotschall@kunde.example", "hint": "x"},
        )
        task = Task.objects.get(name="matter-mail")
        self.assertEqual(task.inputs["to"], "gotschall@kunde.example")
        self.assertEqual(task.inputs["mailbox_urn"], str(self.gds.urn))
        self.client.post(
            reverse("web:matter_action", args=[self.matter.pk, "brief"]), {"sender": "privat"}
        )
        letter = Task.objects.get(name="matter-letter")
        run = self.run_of(letter, {"recipient": "A", "subject": "Betreff", "text": "Text"})
        page = self.client.get(url)
        word_url = reverse("web:matter_letter_word", args=[self.matter.pk, run.pk])
        self.assertContains(page, word_url)
        download = self.client.get(word_url)
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")
        self.assertTrue(download["Content-Disposition"].startswith("attachment"))
