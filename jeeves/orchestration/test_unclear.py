"""Ways forward from an unclear proposal (ADR 0075)."""

from __future__ import annotations

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.context.models import Source
from jeeves.orchestration import unclear
from jeeves.orchestration.models import Task, Todo
from jeeves.orchestration.service import OfferError
from jeeves.skills.models import SkillRun

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class UnclearProposalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        self.mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.org", contexts=["perculasoft"]
        )
        self.mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="m1",
            subject="Optana zeigt Kommissionskunden",
            sender="kunde@example.org",
            status=MailMessage.Status.INGESTED,
        )
        self.mail_urn = str(self.mail.urn)
        Source.objects.create(
            urn=self.mail_urn, kind="mail", title="Optana zeigt Kommissionskunden"
        )
        self.event_urn = "jeeves:event:7"
        self.task = Task.objects.create(
            kind=Task.Kind.AGENT,
            name="mail-butler",
            inputs={"event": {"type": "mail.received", "object_urn": self.mail_urn}},
            origin=Task.Origin.EVENT,
            origin_urn=self.event_urn,
            contexts=["perculasoft"],
            status=Task.Status.DONE,
            on_behalf_of=self.user,
        )
        self.agent_run = AgentRun.objects.create(
            agent="mail-butler",
            status=AgentRun.Status.UNCLEAR,
            phase=AgentRun.Phase.DONE,
            inputs={"event": {"type": "mail.received", "object_urn": self.mail_urn}},
            task_urn=str(self.task.urn),
            on_behalf_of=self.user,
        )
        self.proposal = Proposal.objects.create(
            skill="agent:mail-butler",
            run_urn=str(self.agent_run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="mail-butler: Die Mail ist ein Issue zur Fura-Software",
            summary="Ich konnte kein Agira-Projekt bestimmen.",
            fingerprint="f",
            contexts=["perculasoft"],
            on_behalf_of=self.user,
        )

    def skill_proposal(self, skill, inputs, status=Proposal.Status.UNCLEAR):
        run = SkillRun.objects.create(
            skill=skill,
            status=SkillRun.Status.UNCLEAR,
            inputs=inputs,
            reasoning="Kein Projekt in der Mail genannt.",
            task_urn="jeeves:task:999999",
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill=skill,
            run_urn=str(run.urn),
            category="C",
            status=status,
            title="Issue aus Mail",
            fingerprint="f",
            on_behalf_of=self.user,
        )

    # Subject -------------------------------------------------------------------------------

    def test_the_subject_of_an_agent_proposal_is_its_mail(self):
        subject = unclear.subject_of(self.proposal)
        self.assertEqual(subject.urn, self.mail_urn)
        self.assertEqual(subject.kind, "mail")
        self.assertIsNotNone(subject.source)

    def test_the_subject_of_a_skill_proposal_comes_from_its_inputs(self):
        proposal = self.skill_proposal("source-letter", {"source_urn": "outline:document:abc"})
        self.assertEqual(unclear.subject_of(proposal).urn, "outline:document:abc")
        self.assertIsNone(unclear.subject_of(proposal).source)

    # Todo ----------------------------------------------------------------------------------

    def test_the_todo_text_is_built_by_code_from_title_summary_and_source(self):
        text = unclear.todo_text(self.proposal)
        self.assertTrue(text.startswith("mail-butler: Die Mail ist ein Issue"))
        self.assertIn("Ich konnte kein Agira-Projekt bestimmen.", text)
        self.assertIn(self.mail_urn, text)

    def test_the_skill_reasoning_reaches_the_todo_text(self):
        proposal = self.skill_proposal("mail-to-agira-issue", {"mail_urn": self.mail_urn})
        self.assertIn("Jeeves war unsicher: Kein Projekt", unclear.todo_text(proposal))

    def test_a_todo_closes_the_unclear_proposal_as_done(self):
        todo = unclear.to_todo(self.proposal, "Optana-Bug klären", by_user=self.user)
        self.assertEqual(todo.text, "Optana-Bug klären")
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, Proposal.Status.DISMISSED)
        self.assertIn(str(todo.urn), self.proposal.decision_note)
        entry = AuditEntry.objects.get(action="orchestration.unclear_followed_up")
        self.assertEqual(entry.details, {"step": "todo", "follow_up": str(todo.urn)})

    def test_only_an_unclear_proposal_becomes_a_todo(self):
        proposal = self.skill_proposal(
            "mail-to-agira-issue", {"mail_urn": self.mail_urn}, status=Proposal.Status.PENDING
        )
        with self.assertRaises(unclear.approvals.ProposalError):
            unclear.to_todo(proposal, "x", by_user=self.user)
        self.assertFalse(Todo.objects.exists())

    # Retry ---------------------------------------------------------------------------------

    def test_the_agent_runs_again_with_its_inputs_and_the_hint(self):
        task = unclear.retry(self.proposal, hint="Bug in Fura, Projekt Optana", by_user=self.user)
        self.assertEqual(task.kind, Task.Kind.AGENT)
        self.assertEqual(task.name, "mail-butler")
        self.assertEqual(task.origin, Task.Origin.USER)
        self.assertEqual(task.origin_urn, self.event_urn)
        self.assertEqual(task.contexts, ["perculasoft"])
        self.assertEqual(
            task.inputs,
            {
                "event": {"type": "mail.received", "object_urn": self.mail_urn},
                "hint": "Bug in Fura, Projekt Optana",
            },
        )
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, Proposal.Status.DISMISSED)
        self.assertIn("Erneut versucht mit Hinweis", self.proposal.decision_note)

    def test_a_retry_while_the_first_still_runs_is_refused(self):
        unclear.retry(self.proposal, by_user=self.user)
        other = Proposal.objects.create(
            skill="agent:mail-butler",
            run_urn=str(self.agent_run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="x",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        with self.assertRaises(OfferError):
            unclear.retry(other, by_user=self.user)
        self.assertEqual(Task.objects.filter(origin=Task.Origin.USER).count(), 1)

    def test_a_skill_runs_again_and_an_old_hint_is_replaced(self):
        proposal = self.skill_proposal(
            "mail-to-agira-issue", {"mail_urn": self.mail_urn, "hint": "alt"}
        )
        plan = unclear.retry_plan(proposal)
        self.assertEqual(plan.hint_key, "hint")
        task = unclear.retry(proposal, hint="neu", by_user=self.user)
        self.assertEqual(task.inputs, {"mail_urn": self.mail_urn, "hint": "neu"})

    def test_a_skill_without_a_hint_input_runs_again_without_one(self):
        proposal = self.skill_proposal("mark-mail", {"mail_urn": self.mail_urn, "kind": "info"})
        self.assertEqual(unclear.retry_plan(proposal).hint_key, "")
        task = unclear.retry(proposal, hint="egal", by_user=self.user)
        self.assertNotIn("hint", task.inputs)

    def test_no_retry_for_a_closed_or_unknown_run(self):
        proposal = self.skill_proposal(
            "mail-to-agira-issue", {"mail_urn": self.mail_urn}, status=Proposal.Status.DISMISSED
        )
        self.assertIsNone(unclear.retry_plan(proposal))
        unknown = self.skill_proposal("no-such-skill", {"mail_urn": self.mail_urn})
        self.assertIsNone(unclear.retry_plan(unknown))
        with self.assertRaises(OfferError):
            unclear.retry(unknown, by_user=self.user)

    # Pages ---------------------------------------------------------------------------------

    def test_the_page_offers_the_ways_forward(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[self.proposal.pk]))
        self.assertContains(page, "Wie weiter?")
        self.assertContains(page, reverse("web:proposal_unclear_retry", args=[self.proposal.pk]))
        self.assertContains(page, reverse("web:proposal_unclear_todo", args=[self.proposal.pk]))
        self.assertContains(page, "Mit Hinweis erneut versuchen")
        self.assertContains(page, "Support ausarbeiten")
        self.assertContains(page, "Einem Vorgang zuordnen")
        # The mail skills are shown open, as "Stattdessen".
        self.assertContains(page, "Stattdessen")
        self.assertContains(page, "Erledigt")

    def test_a_pending_proposal_shows_none_of_it(self):
        proposal = self.skill_proposal(
            "mail-to-agira-issue", {"mail_urn": self.mail_urn}, status=Proposal.Status.PENDING
        )
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk]))
        self.assertNotContains(page, "Wie weiter?")

    def test_posting_the_todo_and_the_retry(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("web:proposal_unclear_retry", args=[self.proposal.pk]), {"hint": "Optana"}
        )
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
        self.assertTrue(Task.objects.filter(origin=Task.Origin.USER, name="mail-butler").exists())
        proposal = self.skill_proposal("mail-to-agira-issue", {"mail_urn": self.mail_urn})
        response = self.client.post(
            reverse("web:proposal_unclear_todo", args=[proposal.pk]), {"text": "Klären"}
        )
        todo = Todo.objects.get()
        self.assertRedirects(
            response, reverse("web:todo", args=[todo.pk]), fetch_redirect_response=False
        )

    def test_another_users_proposal_is_not_found(self):
        stranger = get_user_model().objects.create_user("fremd", password="pw")
        self.client.force_login(stranger)
        response = self.client.post(
            reverse("web:proposal_unclear_todo", args=[self.proposal.pk]), {"text": "x"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Todo.objects.exists())
