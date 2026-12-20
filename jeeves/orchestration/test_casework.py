"""Handing unclear cases to the case worker (ADR 0101)."""

from __future__ import annotations

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.agents.models import AgentRun
from jeeves.approvals.models import Proposal
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.context.models import Source
from jeeves.orchestration import casework
from jeeves.orchestration.models import Task
from jeeves.orchestration.service import OfferError
from jeeves.skills.models import SkillRun, WebSource

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY], JEEVES_CASE_AUTOSTART=True)
class CaseWorkTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        conn = Connection.objects.create(
            name="M365", slug="m365ca", kind=Connection.Kind.M365, config={}
        )
        mailbox = Mailbox.objects.create(
            connection=conn, address="ca@example.org", contexts=["perculasoft"]
        )
        self.mail = MailMessage.objects.create(
            mailbox=mailbox,
            graph_id="m1",
            subject="Ihr Konto wird gesperrt",
            sender="service@paypa1.example",
            status=MailMessage.Status.INGESTED,
        )
        self.mail_urn = str(self.mail.urn)
        Source.objects.create(urn=self.mail_urn, kind="mail", title="Ihr Konto wird gesperrt")
        self.task = Task.objects.create(
            kind=Task.Kind.AGENT,
            name="mail-butler",
            inputs={"event": {"type": "mail.received", "object_urn": self.mail_urn}},
            origin=Task.Origin.EVENT,
            origin_urn="jeeves:event:7",
            contexts=["perculasoft"],
            status=Task.Status.DONE,
            on_behalf_of=self.user,
        )
        self.run = AgentRun.objects.create(
            agent="mail-butler",
            status=AgentRun.Status.UNCLEAR,
            phase=AgentRun.Phase.DONE,
            inputs={"event": {"type": "mail.received", "object_urn": self.mail_urn}},
            summary="Weiß nicht, ob echt.",
            task_urn=str(self.task.urn),
            on_behalf_of=self.user,
        )
        self.proposal = Proposal.objects.create(
            skill="agent:mail-butler",
            run_urn=str(self.run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="mail-butler: Weiß nicht, ob echt.",
            fingerprint="f",
            contexts=["perculasoft"],
            on_behalf_of=self.user,
        )
        self.run.proposal_urn = str(self.proposal.urn)
        self.run.save()

    def case_task(self):
        return Task.objects.get(name=casework.CASE_AGENT)

    # Inputs --------------------------------------------------------------------------------

    def test_inputs_are_built_by_code_from_the_mail(self):
        inputs = casework.case_inputs(self.proposal, hint="  prüf Phishing ")
        self.assertEqual(inputs["subject_urn"], self.mail_urn)
        self.assertEqual(inputs["proposal_urn"], str(self.proposal.urn))
        self.assertEqual(inputs["sender"], "service@paypa1.example")
        self.assertEqual(inputs["mailbox"], "ca@example.org")
        self.assertEqual(inputs["trigger"]["name"], "mail-butler")
        self.assertEqual(inputs["hint"], "prüf Phishing")

    def test_proposal_without_mail_or_file_is_not_offered(self):
        run = SkillRun.objects.create(
            skill="source-letter",
            status=SkillRun.Status.UNCLEAR,
            inputs={"source_urn": "outline:document:abc"},
            task_urn="jeeves:task:999999",
            on_behalf_of=self.user,
        )
        proposal = Proposal.objects.create(
            skill="source-letter",
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="Brief",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        self.assertFalse(casework.offered(proposal))

    # Autostart -----------------------------------------------------------------------------

    def test_unclear_run_starts_the_case_worker(self):
        task = casework.autostart(self.task, self.run)
        self.assertEqual(task.name, casework.CASE_AGENT)
        self.assertEqual(task.origin, Task.Origin.EVENT)
        self.assertEqual(task.origin_urn, str(self.proposal.urn))
        self.assertEqual(task.inputs["subject_urn"], self.mail_urn)

    def test_autostart_happens_once(self):
        casework.autostart(self.task, self.run)
        self.assertIsNone(casework.autostart(self.task, self.run))
        self.assertEqual(Task.objects.filter(name=casework.CASE_AGENT).count(), 1)

    @override_settings(JEEVES_CASE_AUTOSTART=False)
    def test_autostart_can_be_switched_off(self):
        self.assertIsNone(casework.autostart(self.task, self.run))

    def test_case_worker_does_not_start_itself(self):
        self.task.name = casework.CASE_AGENT
        self.assertIsNone(casework.autostart(self.task, self.run))

    def test_a_run_that_is_not_unclear_starts_nothing(self):
        self.run.status = AgentRun.Status.OK
        self.assertIsNone(casework.autostart(self.task, self.run))

    def test_closed_proposal_starts_nothing(self):
        self.proposal.status = Proposal.Status.DISMISSED
        self.proposal.save()
        self.assertIsNone(casework.autostart(self.task, self.run))

    # Click ---------------------------------------------------------------------------------

    def test_click_starts_the_case_worker_with_the_hint(self):
        self.assertTrue(casework.offered(self.proposal))
        task = casework.start(self.proposal, by_user=self.user, hint="Phishing?")
        self.assertEqual(task.origin, Task.Origin.USER)
        self.assertEqual(task.inputs["hint"], "Phishing?")
        self.assertFalse(casework.offered(self.proposal))

    def test_second_click_while_running_is_refused(self):
        casework.start(self.proposal, by_user=self.user)
        with self.assertRaises(OfferError) as caught:
            casework.start(self.proposal, by_user=self.user)
        self.assertEqual(caught.exception.reason, "already_running")

    def test_case_workers_own_proposal_is_not_offered(self):
        self.proposal.skill = f"agent:{casework.CASE_AGENT}"
        self.assertFalse(casework.offered(self.proposal))

    # End -----------------------------------------------------------------------------------

    def finished_case(self):
        task = casework.start(self.proposal, by_user=self.user)
        run = AgentRun.objects.create(
            agent=casework.CASE_AGENT,
            status=AgentRun.Status.UNCLEAR,
            phase=AgentRun.Phase.DONE,
            outcome=AgentRun.Outcome.GAVE_UP,
            inputs=task.inputs,
            task_urn=str(task.urn),
            hypotheses=[
                {
                    "key": "H1",
                    "statement": "Phishing",
                    "status": "confirmed",
                    "confidence": "high",
                    "history": [{"step": 1, "status": "confirmed", "evidence": "Domain falsch"}],
                }
            ],
            steps=[
                {
                    "index": 0,
                    "kind": "search",
                    "query": "paypa1",
                    "status": "empty",
                    "finding": "Nie zuvor geschrieben.",
                    "useful": True,
                }
            ],
            on_behalf_of=self.user,
        )
        own = Proposal.objects.create(
            skill=f"agent:{casework.CASE_AGENT}",
            run_urn=str(run.urn),
            category="C",
            status=Proposal.Status.UNCLEAR,
            title="case-worker: Phishing",
            fingerprint="f",
            on_behalf_of=self.user,
        )
        run.proposal_urn = str(own.urn)
        run.save()
        task.run_urn = str(run.urn)
        task.status = Task.Status.DONE
        task.save()
        return task, run, own

    def test_finished_case_folds_the_origin_proposal(self):
        task, run, own = self.finished_case()
        self.assertEqual(casework.finished(task, run), 1)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, Proposal.Status.FOLDED)
        self.assertIn(str(own.urn), self.proposal.decision_note)

    def test_finished_other_agent_folds_nothing(self):
        self.assertEqual(casework.finished(self.task, self.run), 0)

    def test_case_file_is_found_from_both_proposals(self):
        task, run, own = self.finished_case()
        self.assertEqual(casework.case_file_run(own), run)
        self.assertEqual(casework.case_file_run(self.proposal), run)
        view = casework.case_file(run)
        self.assertEqual(view["outcome"], "Aufgegeben")
        self.assertEqual(view["steps"][0]["what"], "paypa1")
        self.assertTrue(view["steps"][0]["useful"])

    # Web -----------------------------------------------------------------------------------

    def test_button_and_view(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[self.proposal.pk]))
        self.assertContains(page, "Bis zur Lösung bearbeiten")
        response = self.client.post(
            reverse("web:proposal_case_work", args=[self.proposal.pk]), {"hint": "Phishing?"}
        )
        self.assertRedirects(
            response,
            reverse("web:proposal", args=[self.proposal.pk]),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.case_task().inputs["hint"], "Phishing?")
        again = self.client.post(reverse("web:proposal_case_work", args=[self.proposal.pk]))
        self.assertEqual(again.status_code, 302)
        self.assertEqual(Task.objects.filter(name=casework.CASE_AGENT).count(), 1)

    def test_case_file_is_shown(self):
        _, run, own = self.finished_case()
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:proposal", args=[own.pk]))
        self.assertContains(page, "Fallakte")
        self.assertContains(page, "Domain falsch")
        self.assertContains(page, "Nie zuvor geschrieben.")

    def test_foreign_proposal_is_404(self):
        other = get_user_model().objects.create_user("x", password="pw")
        self.client.force_login(other)
        response = self.client.post(reverse("web:proposal_case_work", args=[self.proposal.pk]))
        self.assertEqual(response.status_code, 404)


class CaseFileViewTests(TestCase):
    def test_lookup_and_rule_error_are_shown_plainly(self):
        tool = casework._step_view(
            {
                "index": 0,
                "kind": "tool",
                "tool": "agira/list_open_items",
                "arguments": {"project": 7},
                "status": "ok",
            }
        )
        self.assertEqual(tool["what"], 'agira/list_open_items {"project": 7}')
        self.assertEqual(str(tool["kind"]), "Nachgeschlagen")
        self.assertEqual(tool["error"], "")
        skill = casework._step_view(
            {
                "index": 1,
                "kind": "skill",
                "skill": "mail-to-agira-issue",
                "status": "error",
                "error_type": "missing_rule_target",
            }
        )
        self.assertIn("Keine Regel legt das Ziel fest", skill["error"])
        refused = casework._step_view(
            {"index": 2, "kind": "tool", "status": "error", "result": {"error_type": "x"}}
        )
        self.assertEqual(refused["error"], "x")
        research = casework._step_view(
            {
                "index": 3,
                "kind": "research",
                "product": "Phönix",
                "question": "Wo?",
                "status": "error",
                "error_type": "missing_research_rule",
            }
        )
        self.assertEqual(research["what"], "Phönix: Wo?")
        self.assertIn("Support-Regel", research["error"])

    def test_web_round_shows_its_queries_and_the_pages_read(self):
        step = casework._step_view(
            {
                "index": 0,
                "kind": "skill",
                "skill": "web-research-round",
                "inputs": {"question": "Erstattung?", "queries": ["shapr3d refund", "abo"]},
                "status": "ok",
            }
        )
        self.assertEqual(str(step["kind"]), "Im Web gesucht")
        self.assertEqual(step["what"], "shapr3d refund; abo")
        limit = casework._step_view(
            {
                "index": 1,
                "kind": "skill",
                "skill": "web-research-round",
                "status": "error",
                "error_type": "web_limit",
            }
        )
        self.assertIn("aufgebraucht", limit["error"])
        user = get_user_model().objects.create_user("christian")
        run = AgentRun.objects.create(
            agent="case-worker", inputs={}, task_urn="jeeves:task:9", on_behalf_of=user
        )
        WebSource.objects.create(
            task_urn="jeeves:task:9",
            url="https://vendor.example/refund",
            origin="search",
            status="read",
        )
        WebSource.objects.create(
            task_urn="jeeves:task:9", url="http://old.example/", origin="search", status="read"
        )
        WebSource.objects.create(
            task_urn="jeeves:task:9", url="https://unread.example/", origin="search"
        )
        WebSource.objects.create(
            task_urn="jeeves:task:8", url="https://other.example/", origin="search", status="read"
        )
        urls = [p.url for p in casework.case_file(run)["web_pages"]]
        self.assertEqual(urls, ["https://vendor.example/refund"])

    def test_texts_to_copy_are_shown_escaped(self):
        user = get_user_model().objects.create_user("christian2")
        run = AgentRun.objects.create(
            agent="case-worker",
            inputs={},
            task_urn="jeeves:task:10",
            on_behalf_of=user,
            steps=[
                {
                    "index": 0,
                    "kind": "skill",
                    "skill": "draft-text",
                    "inputs": {"purpose": "Support-Ticket bei Shapr3D", "content": "x"},
                    "status": "ok",
                    "result": {
                        "title": "Erstattungsantrag",
                        "where": "support.shapr3d.com",
                        "subject": "Refund request",
                        "text": "Hello <b>team</b>,\nplease refund.",
                    },
                },
                {"index": 1, "kind": "skill", "skill": "draft-text", "status": "unclear"},
            ],
        )
        view = casework.case_file(run)
        self.assertEqual(len(view["texts"]), 1)
        self.assertEqual(str(view["steps"][0]["kind"]), "Text entworfen")
        self.assertEqual(view["steps"][0]["what"], "Support-Ticket bei Shapr3D")
        from django.template.loader import render_to_string

        html = render_to_string("web/_case_file.html", {"case_file": view})
        self.assertIn("Texte zum Kopieren", html)
        self.assertIn("Hello &lt;b&gt;team&lt;/b&gt;", html)
        self.assertIn('data-copy="case-text-1"', html)
        self.assertIn('value="Refund request"', html)
