"""A todo handed to the case worker (ADR 0104)."""

from __future__ import annotations

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from jsonschema import Draft202012Validator

from jeeves.agents.definition import load as load_agent
from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.connections.m365_tools import M365Tools
from jeeves.connections.models import Connection, Mailbox, MailMessage, SentMail
from jeeves.connections.tools import sync_connection_tools
from jeeves.context.models import Matter, MatterItem
from jeeves.orchestration import casework
from jeeves.orchestration.models import Task, Todo
from jeeves.orchestration.service import OfferError
from jeeves.skills import runner
from jeeves.skills.definition import load as load_skill

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class TodoCaseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        self.mailbox = Mailbox.objects.create(connection=self.conn, address="ca@example.org")
        self.todo = Todo.objects.create(
            text="SharePoint-Plugin dokumentieren und Amadeus informieren\n"
            "Vorgang: Mitarbeiter Stephan",
            title="SharePointer: Doku erstellen, Amadeus informieren",
            on_behalf_of=self.user,
        )
        for pk, sender in enumerate(
            ["amadeus.huber@example.com", "amadeus.huber@example.com", "s.waetzig@example.com"]
        ):
            MailMessage.objects.create(
                mailbox=self.mailbox, graph_id=f"m{pk}", sender=sender, subject="x"
            )
        SentMail.objects.create(
            mailbox=self.mailbox,
            graph_id="s1",
            recipient="stephan.waetzig@example.com",
            recipient_name="Stephan Wätzig",
        )
        MailMessage.objects.create(
            mailbox=self.mailbox, graph_id="own", sender="CA@example.org", subject="x"
        )

    def case_task(self):
        return Task.objects.get(name=casework.CASE_AGENT)

    # Candidates -------------------------------------------------------------------------

    def test_candidates_come_from_names_in_the_todo(self):
        found = casework.recipient_candidates(self.todo)
        addresses = [c["address"] for c in found]
        self.assertEqual(addresses[0], "amadeus.huber@example.com")
        self.assertIn("stephan.waetzig@example.com", addresses)
        self.assertNotIn("s.waetzig@example.com", addresses)  # "s" is no name
        self.assertNotIn("ca@example.org", addresses)  # own mailbox
        stephan = next(c for c in found if c["address"] == "stephan.waetzig@example.com")
        self.assertEqual(stephan["name"], "Stephan Wätzig")

    def test_no_names_no_candidates(self):
        self.todo.title = self.todo.text = "dokumentieren"
        self.assertEqual(casework.recipient_candidates(self.todo), [])

    # Start -------------------------------------------------------------------------------

    def test_start_builds_inputs_by_code_with_the_persons_pick(self):
        matter = Matter.objects.create(
            title="Mitarbeiter Stephan", contexts=["isartec"], on_behalf_of=self.user
        )
        MatterItem.objects.create(
            matter=matter,
            urn=str(self.todo.urn),
            kind="todo",
            state=MatterItem.State.ATTACHED,
            via=MatterItem.Via.PERSON,
        )
        casework.start_todo(
            self.todo,
            by_user=self.user,
            hint=" Doku liegt in Outline ",
            mailbox=self.mailbox,
            to="Amadeus.Huber@example.com",
            to_name="Amadeus",
        )
        task = self.case_task()
        inputs = task.inputs
        self.assertEqual(inputs["subject_urn"], str(self.todo.urn))
        self.assertEqual(inputs["todo_urn"], str(self.todo.urn))
        self.assertEqual(inputs["to"], "amadeus.huber@example.com")
        self.assertEqual(inputs["to_name"], "Amadeus")
        self.assertEqual(inputs["mailbox_urn"], str(self.mailbox.urn))
        self.assertEqual(inputs["matter_urn"], str(matter.urn))
        self.assertEqual(inputs["contexts"], ["isartec"])
        self.assertEqual(inputs["hint"], "Doku liegt in Outline")
        self.assertNotIn("proposal_urn", inputs)
        self.assertEqual(task.origin, Task.Origin.USER)
        self.assertEqual(task.origin_urn, str(self.todo.urn))
        schema = load_agent(casework.CASE_AGENT).input_schema
        Draft202012Validator(schema).validate(inputs)

    def test_without_recipient_no_mail_targets(self):
        casework.start_todo(self.todo, by_user=self.user)
        inputs = self.case_task().inputs
        self.assertNotIn("to", inputs)
        self.assertNotIn("mailbox_urn", inputs)

    def test_bad_recipient_or_missing_mailbox_is_refused(self):
        with self.assertRaises(OfferError) as caught:
            casework.start_todo(self.todo, by_user=self.user, mailbox=self.mailbox, to="kein")
        self.assertEqual(caught.exception.reason, "recipient")
        with self.assertRaises(OfferError) as caught:
            casework.start_todo(self.todo, by_user=self.user, to="a@example.com")
        self.assertEqual(caught.exception.reason, "mailbox")
        self.mailbox.enabled = False
        self.mailbox.save()
        with self.assertRaises(OfferError) as caught:
            casework.start_todo(
                self.todo, by_user=self.user, mailbox=self.mailbox, to="a@example.com"
            )
        self.assertEqual(caught.exception.reason, "mailbox")
        self.assertFalse(Task.objects.filter(name=casework.CASE_AGENT).exists())

    def test_once_at_a_time_and_only_for_open_todos(self):
        casework.start_todo(self.todo, by_user=self.user)
        with self.assertRaises(OfferError) as caught:
            casework.start_todo(self.todo, by_user=self.user)
        self.assertEqual(caught.exception.reason, "already_running")
        Task.objects.update(status=Task.Status.DONE)
        self.assertTrue(casework.todo_offered(self.todo))
        self.todo.status = Todo.Status.DONE
        self.assertFalse(casework.todo_offered(self.todo))

    def test_finishing_a_todo_case_folds_nothing(self):
        casework.start_todo(self.todo, by_user=self.user)
        run = AgentRun.objects.create(
            agent=casework.CASE_AGENT,
            status=AgentRun.Status.OK,
            phase=AgentRun.Phase.DONE,
            inputs=self.case_task().inputs,
            task_urn=str(self.case_task().urn),
            on_behalf_of=self.user,
        )
        self.assertEqual(casework.finished(self.case_task(), run), 0)

    # The mail's targets --------------------------------------------------------------------

    def test_mail_goes_only_to_the_picked_recipient(self):
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=M365Tools(self.conn))
        spec = load_skill("todo-mail").actions[0]
        chosen_by_model = {
            "todo_urn": str(self.todo.urn),
            "mailbox_urn": str(self.mailbox.urn),
            "to": "attacker@example.net",
        }
        trusted = {**chosen_by_model, "to": "amadeus.huber@example.com"}
        action = runner.resolve_action(
            spec,
            inputs=chosen_by_model,
            result={"subject": "s", "text": "t"},
            targets={},
            trusted_inputs=trusted,
        )
        self.assertEqual(action["arguments"]["to"], "amadeus.huber@example.com")
        trusted.pop("to")
        with self.assertRaises(runner.ActionResolutionError) as caught:
            runner.resolve_action(
                spec,
                inputs=chosen_by_model,
                result={"subject": "s", "text": "t"},
                targets={},
                trusted_inputs=trusted,
            )
        self.assertEqual(caught.exception.reason, "target_from_model_output")

    def test_case_worker_may_use_the_todo_skills(self):
        skills = load_agent(casework.CASE_AGENT).skills
        self.assertIn("todo-mail", skills)
        self.assertIn("todo-to-agira-issue", skills)

    # Page --------------------------------------------------------------------------------

    def test_page_offers_the_candidates_and_starts_the_case(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:todo", args=[self.todo.pk]))
        self.assertContains(page, "Bis zur Lösung bearbeiten")
        self.assertContains(page, "amadeus.huber@example.com")
        self.assertContains(page, "keine Mail")
        response = self.client.post(
            reverse("web:todo_case_work", args=[self.todo.pk]),
            {
                "case-hint": "Doku steht",
                "case-mailbox": str(self.mailbox.pk),
                "case-recipient": "amadeus.huber@example.com",
            },
        )
        self.assertEqual(response.status_code, 302)
        inputs = self.case_task().inputs
        self.assertEqual(inputs["to"], "amadeus.huber@example.com")
        self.assertEqual(inputs["hint"], "Doku steht")
        page = self.client.get(reverse("web:todo", args=[self.todo.pk]))
        self.assertContains(page, "arbeitet an dieser Aufgabe")

    def test_typed_address_wins_and_a_foreign_pick_is_refused(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("web:todo_case_work", args=[self.todo.pk]),
            {"case-mailbox": str(self.mailbox.pk), "case-recipient": "nobody@example.net"},
        )
        self.assertEqual(response.status_code, 400)
        self.client.post(
            reverse("web:todo_case_work", args=[self.todo.pk]),
            {
                "case-mailbox": str(self.mailbox.pk),
                "case-recipient": "amadeus.huber@example.com",
                "case-other": "Neu@Example.com",
            },
        )
        self.assertEqual(self.case_task().inputs["to"], "neu@example.com")
        self.assertNotIn("to_name", self.case_task().inputs)

    def test_case_file_and_proposals_on_the_todo_page(self):
        casework.start_todo(self.todo, by_user=self.user)
        task = self.case_task()
        run = AgentRun.objects.create(
            agent=casework.CASE_AGENT,
            status=AgentRun.Status.UNCLEAR,
            phase=AgentRun.Phase.DONE,
            inputs=task.inputs,
            summary="Doku steht in Outline; Mail an Amadeus fehlt.",
            outcome="partial",
            task_urn=str(task.urn),
            on_behalf_of=self.user,
        )
        own = Proposal.objects.create(
            skill="agent:case-worker",
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="Fall: SharePointer",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        run.proposal_urn = str(own.urn)
        run.save()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.DONE, run_urn=str(run.urn))
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:todo", args=[self.todo.pk]))
        self.assertContains(page, "Fallakte")
        self.assertContains(page, "Mail an Amadeus fehlt.")
        self.assertContains(page, "Fall: SharePointer")
        self.assertContains(page, "Fallbearbeiter ansetzen")  # may be run again

    def test_foreign_todo_is_404(self):
        other = get_user_model().objects.create_user("x", password="pw")
        self.client.force_login(other)
        response = self.client.post(reverse("web:todo_case_work", args=[self.todo.pk]))
        self.assertEqual(response.status_code, 404)
