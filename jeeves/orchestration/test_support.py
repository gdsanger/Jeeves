"""Support cases (ADR 0057): work out a source, research the code read-only, propose issue and
answer only through approvals."""

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

import yaml
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from jeeves.agents import code_research
from jeeves.agents.tests import SequenceProvider, TempDefinitions
from jeeves.ai.models import AiCall, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.connections.models import Connection, Mailbox, MailMessage, Tool
from jeeves.context.models import Source
from jeeves.orchestration import service, support
from jeeves.orchestration.models import SupportCase, Task
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.test_suggestions import offering_skill
from jeeves.orchestration.tests import Jobs
from jeeves.rules.models import Rule

# The real input schema: what code builds for a case must pass the skill's own check.
REAL_INPUT = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "skills" / "support-case" / "jeeves.yaml").read_text()
)["input_schema"]

GOOD = {
    "assessment": "bug",
    "product": "Agira",
    "summary": "Kunde meldet, dass der Export leer ist.",
    "related": "- #12 Export leer: gleiche Meldung, damals Cache",
    "answer": "Hallo Herr Huber,\n\ndanke für die Meldung. Wir sehen uns das an.",
    "issue_title": "Export liefert leere Datei",
    "issue_description": "## Ausgangslage\nExport leer.\n## Akzeptanzkriterien\n- [ ] Export",
    "needs_code_research": True,
    "code_question": "Wo wird der Export gebaut und wann ist er leer?",
}


def envelope(result, status="ok"):
    return json.dumps(
        {"status": status, "result": result, "confidence": 0.8, "reasoning": "", "title": "Fall"}
    )


@override_settings(
    JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()],
    JEEVES_SUPPORT_SKILL="support",
    JEEVES_SUGGESTION_SKILL="",
    ANTHROPIC_API_KEY="sk-test",
)
class SupportBase(TempDefinitions):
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
        offering_skill(self.root / "skills", "support", "Support", input_schema=REAL_INPUT)
        m365 = Connection.objects.create(name="M365", slug="m365ca", kind=Connection.Kind.M365)
        self.mailbox = Mailbox.objects.create(connection=m365, address="ca@example.org")
        self.mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="g1",
            subject="Export geht nicht",
            sender="kunde@example.com",
            status=MailMessage.Status.INGESTED,
        )
        self.mail_urn = str(self.mail.urn)
        Source.objects.create(
            urn=self.mail_urn, kind="mail", title="Export geht nicht", status="indexed"
        )
        agira = Connection.objects.create(name="Agira", slug="agira", kind=Connection.Kind.MCP)
        Tool.objects.create(
            connection=agira,
            name="create_item",
            schema_hash="x",
            classification=Tool.Classification.WRITE,
            target_args=["project_id", "type_id"],
        )
        Tool.objects.create(
            connection=m365,
            name="draft_mail",
            schema_hash="x",
            classification=Tool.Classification.WRITE,
            target_args=["mailbox_urn", "to"],
        )

    def rule(self, **targets):
        return Rule.objects.create(
            name="Support Agira",
            skill="support",
            conditions=[{"field": "result.product", "op": "eq", "value": "Agira"}],
            effect={"targets": targets},
        )

    def worked_out(self, result=GOOD):
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(result)])):
            with self.captureOnCommitCallbacks(execute=True):
                case = support.start(self.mail_urn, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        return case

    def github(self):
        connection = Connection.objects.create(
            name="GitHub", slug="github", kind=Connection.Kind.GITHUB
        )
        connection.set_secret("ghp_readonly")
        connection.save()


class SupportCaseTests(SupportBase):
    # Start and analysis

    def test_start_queues_the_skill_once_per_source(self):
        with Jobs(self) as q:
            with self.captureOnCommitCallbacks(execute=True):
                case = support.start(self.mail_urn, by_user=self.user)
                again = support.start(self.mail_urn, by_user=self.user)
        self.assertEqual(case.pk, again.pk)
        task = Task.objects.get(name="support")
        self.assertEqual(
            (task.followup, task.origin_urn, task.inputs),
            (
                Task.Followup.SUPPORT_CASE,
                str(case.urn),
                {"source_urn": self.mail_urn, "title": "Export geht nicht"},
            ),
        )
        self.assertEqual(len(q.queue), 1)

    def test_unknown_source_is_refused(self):
        for urn, reason in (("kaputt", "invalid_source"), ("jeeves:mail:999", "unknown_source")):
            with self.assertRaises(OfferError) as ctx:
                support.start(urn, by_user=self.user)
            self.assertEqual(ctx.exception.reason, reason)
        self.assertFalse(SupportCase.objects.exists())

    def test_result_is_applied_by_code_and_nothing_is_written(self):
        case = self.worked_out()
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertEqual(
            (case.assessment, case.product, case.issue_title),
            ("bug", "Agira", "Export liefert leere Datei"),
        )
        self.assertTrue(case.research_recommended)
        self.assertIn("Akzeptanzkriterien", case.issue_description)
        self.assertFalse(Proposal.objects.exists())
        self.assertGreater(support.costs(case)["analysis"], 0)

    def test_garbage_fields_are_ignored(self):
        bad = {**GOOD, "assessment": "drop table", "issue_title": 5, "needs_code_research": "ja"}
        case = self.worked_out(bad)
        self.assertEqual((case.assessment, case.issue_title), ("", ""))
        self.assertFalse(case.research_recommended)

    def test_failed_analysis_is_visible_and_can_be_repeated(self):
        with Jobs(self) as q, override_provider("fake", SequenceProvider(["kaputt"])):
            with self.captureOnCommitCallbacks(execute=True):
                case = support.start(self.mail_urn, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.assertEqual((case.status, case.error_type), (SupportCase.Status.FAILED, "unclear"))
        with Jobs(self) as q:
            with self.captureOnCommitCallbacks(execute=True):
                support.reanalyse(case, by_user=self.user)
        self.assertEqual(Task.objects.filter(name="support").count(), 2)

    def test_analysis_keeps_the_persons_edits(self):
        case = self.worked_out()
        support.update(case, by_user=self.user, issue_title="Meins", answer_text="Mein Text")
        SupportCase.objects.filter(pk=case.pk).update(
            edited_at=timezone.now() + timedelta(seconds=5)
        )
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(GOOD)])):
            with self.captureOnCommitCallbacks(execute=True):
                support.reanalyse(case, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.assertEqual((case.issue_title, case.answer_text), ("Meins", "Mein Text"))
        self.assertEqual(case.status, SupportCase.Status.READY)

    # Proposals

    def test_issue_needs_a_rule_and_takes_targets_only_from_it(self):
        case = self.worked_out()
        with self.assertRaises(OfferError) as ctx:
            support.propose_issue(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "missing_rule")
        self.assertEqual(support.missing_rule(case), ["github_repo", "agira_project", "agira_type"])
        self.rule(agira_project=4, agira_type=2, github_repo="gdsanger/Agira")
        support.update(case, by_user=self.user, issue_description="Veredelt")
        proposal = support.propose_issue(case, by_user=self.user)
        action = proposal.actions[0]
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(
            action["arguments"],
            {
                "project_id": 4,
                "type_id": 2,
                "title": "Export liefert leere Datei",
                "description": "Veredelt",
            },
        )
        self.assertEqual(action["target_args"], ["project_id", "type_id"])
        with self.assertRaises(OfferError):
            support.propose_issue(case, by_user=self.user)

    def test_issue_goes_to_github_when_the_rule_says_so(self):
        from jeeves.approvals.models import ActionExecution
        from jeeves.orchestration import support_agira

        gh = Connection.objects.create(
            name="GitHub-Issues", slug="github-issues", kind=Connection.Kind.GITHUB_ISSUES
        )
        Tool.objects.create(
            connection=gh,
            name="create_issue",
            schema_hash="x",
            classification=Tool.Classification.WRITE,
            target_args=["repo"],
        )
        case = self.worked_out()
        self.rule(issue_target="github")
        self.assertEqual(support.missing_rule(case), ["github_repo"])
        with self.assertRaises(OfferError) as ctx:
            support.propose_issue(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "missing_rule")
        Rule.objects.all().delete()
        self.rule(issue_target="github", github_repo="gdsanger/Agira")
        self.assertEqual(support.missing_rule(case), [])  # no Agira project or type needed
        proposal = support.propose_issue(case, by_user=self.user)
        action = proposal.actions[0]
        self.assertEqual((action["connection"], action["tool"]), ("github-issues", "create_issue"))
        self.assertEqual(
            action["arguments"],
            {
                "repo": "gdsanger/Agira",
                "title": "Export liefert leere Datei",
                "body": GOOD["issue_description"],
            },
        )
        self.assertEqual(action["target_args"], ["repo"])
        self.assertEqual(proposal.category, "C")

        # Once it ran, code links the created issue from the action's output.
        Proposal.objects.filter(pk=proposal.pk).update(status=Proposal.Status.EXECUTED)
        ActionExecution.objects.create(
            proposal=proposal,
            index=0,
            name="create_issue",
            status=ActionExecution.Status.OK,
            output={"repo": "gdsanger/Agira", "number": 9, "url": "https://evil.example/x"},
        )
        case.refresh_from_db()
        self.assertTrue(support_agira.link_created_issue(case))
        case.refresh_from_db()
        self.assertEqual(case.github_issue, "gdsanger/Agira#9")
        self.assertEqual(case.github_issue_url, "https://github.com/gdsanger/Agira/issues/9")
        self.assertIsNone(case.agira_issue)
        self.assertEqual(support.github_progress(case)["state"], "")
        Source.objects.create(
            urn="github:issue:gdsanger:Agira:9",
            kind="github_issue",
            title="Agira #9: Export",
            status="indexed",
            metadata={"state": "closed"},
        )
        self.assertEqual(support.github_progress(case)["state"], "closed")
        with self.assertRaises(OfferError) as ctx:
            support.propose_issue(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "already_linked")
        page = self.client
        page.force_login(self.user)
        response = page.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(response, "Stand auf GitHub")
        self.assertContains(response, "gdsanger/Agira#9")

    def test_answer_goes_to_the_sender_as_a_draft(self):
        case = self.worked_out()
        proposal = support.propose_answer(case, by_user=self.user)
        action = proposal.actions[0]
        self.assertEqual((action["connection"], action["tool"]), ("m365ca", "draft_mail"))
        self.assertEqual(
            action["arguments"],
            {
                "mailbox_urn": str(self.mailbox.urn),
                "to": "kunde@example.com",
                "subject": "Re: Export geht nicht",
                "text": GOOD["answer"],
            },
        )
        self.assertEqual(proposal.category, "C")

    def test_answer_only_for_a_mail(self):
        Source.objects.create(urn="outline:doc:abc", kind="outline", title="Doku", status="indexed")
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(GOOD)])):
            with self.captureOnCommitCallbacks(execute=True):
                case = support.start("outline:doc:abc", by_user=self.user)
            q.drain()
        case.refresh_from_db()
        with self.assertRaises(OfferError) as ctx:
            support.propose_answer(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "not_mail")

    # Code research

    def test_research_needs_a_repo_rule_and_the_github_connection(self):
        case = self.worked_out()
        with self.assertRaises(OfferError) as ctx:
            support.start_research(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "missing_rule")
        self.rule(github_repo="gdsanger/Agira")
        with self.assertRaises(OfferError) as ctx:
            support.start_research(case, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "not_configured")

    def test_research_runs_as_its_own_task_and_lands_on_the_case(self):
        case = self.worked_out()
        self.rule(github_repo="gdsanger/Agira", agira_project=4, agira_type=2)
        self.github()
        found = {
            "answer": "Der Export filtert nach Mandant.",
            "cause": "Filter fehlt",
            "locations": [{"path": "core/export.py", "lines": "10-20", "note": "Filter"}],
            "fix_idea": "Filter ergänzen",
            "confidence": "mittel",
            "open_questions": [],
            "dropped_locations": 0,
        }
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return code_research.Outcome("ok", result=found, cost_eur=Decimal("0.4"))

        with Jobs(self) as q, mock.patch.object(support.code_research, "research", fake):
            with self.captureOnCommitCallbacks(execute=True):
                task = support.start_research(case, by_user=self.user)
            with self.assertRaises(OfferError):
                support.start_research(case, by_user=self.user)
            q.drain()
        task.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual((task.kind, task.status), (Task.Kind.RESEARCH, Task.Status.DONE))
        self.assertEqual(task.inputs, {"case_urn": str(case.urn), "repo": "gdsanger/Agira"})
        self.assertEqual(calls[0]["repo"], "gdsanger/Agira")
        self.assertEqual(calls[0]["question"], GOOD["code_question"])
        self.assertEqual(case.research, SupportCase.Research.DONE)
        self.assertEqual(case.research_result["locations"][0]["path"], "core/export.py")
        support.take_research_into_issue(case, by_user=self.user)
        case.refresh_from_db()
        self.assertIn("## Code-Recherche", case.issue_description)
        self.assertIn("`core/export.py` 10-20", case.issue_description)
        with self.assertRaises(OfferError):
            support.take_research_into_issue(case, by_user=self.user)

    def test_failed_research_is_shown_on_the_case(self):
        case = self.worked_out()
        self.rule(github_repo="gdsanger/Agira")
        self.github()
        outcome = code_research.Outcome("error", error_type="clone_failed")
        with (
            Jobs(self) as q,
            mock.patch.object(support.code_research, "research", lambda **kw: outcome),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                task = support.start_research(case, by_user=self.user)
            q.drain()
        task.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual(task.status, Task.Status.FAILED)
        self.assertEqual(
            (case.research, case.research_error), (SupportCase.Research.FAILED, "clone_failed")
        )

    def test_an_unclear_research_shows_why(self):
        case = self.worked_out()
        self.rule(github_repo="gdsanger/Agira")
        self.github()
        outcome = code_research.Outcome(
            "unclear",
            error_type="unreadable_output",
            diagnostics={
                "subtype": "success",
                "turns": 31,
                "has_output": False,
                "schema_errors": ["Keine strukturierte Antwort geliefert."],
                "denials": [{"tool": "Bash", "target": ""}],
                "errors": [],
                "text": "Die Ursache liegt in `Startup.cs`.",
            },
        )
        with (
            Jobs(self) as q,
            mock.patch.object(support.code_research, "research", lambda **kw: outcome),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                support.start_research(case, by_user=self.user)
            q.drain()
        case.refresh_from_db()
        self.assertEqual(case.research, SupportCase.Research.UNCLEAR)
        self.assertEqual(case.research_diagnostics["turns"], 31)
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:support_case", args=[case.pk])).content.decode()
        self.assertIn("Diagnose der Sitzung", page)
        self.assertIn("keine Antwort im erwarteten Format", page)
        self.assertIn("Keine strukturierte Antwort geliefert.", page)
        self.assertIn("<code>Bash</code>", page)
        self.assertIn("<code>Startup.cs</code>", page)
        # A new research starts without the old diagnosis.
        with Jobs(self), self.captureOnCommitCallbacks(execute=False):
            support.start_research(case, by_user=self.user)
        case.refresh_from_db()
        self.assertEqual(case.research_diagnostics, {})

    def test_an_interrupted_research_is_never_restarted(self):
        case = self.worked_out()
        self.rule(github_repo="gdsanger/Agira")
        self.github()
        with Jobs(self) as q:
            with self.captureOnCommitCallbacks(execute=True):
                task = support.start_research(case, by_user=self.user)
            q.queue.clear()
            Task.objects.filter(pk=task.pk).update(
                status=Task.Status.RUNNING, updated_at=timezone.now() - timedelta(days=1)
            )
            with self.captureOnCommitCallbacks(execute=True):
                service.recover()
            self.assertEqual(q.queue, [])
        task.refresh_from_db()
        case.refresh_from_db()
        self.assertEqual((task.status, task.error_type), (Task.Status.FAILED, "interrupted"))
        self.assertEqual(case.research, SupportCase.Research.FAILED)

    # App

    def test_pages_and_actions(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:mail"))
        self.assertContains(page, "Support ausarbeiten")
        with Jobs(self) as q, override_provider("fake", SequenceProvider([envelope(GOOD)])):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("web:support_start"), {"source_urn": self.mail_urn}
                )
            q.drain()
        case = SupportCase.objects.get()
        self.assertRedirects(response, reverse("web:support_case", args=[case.pk]))
        page = self.client.get(reverse("web:support_case", args=[case.pk]))
        self.assertContains(page, "Export liefert leere Datei")
        self.assertContains(page, "Regel fehlt")
        self.assertContains(page, "github_repo")
        self.client.post(
            reverse("web:support_case", args=[case.pk]),
            {
                "product": "Agira",
                "issue_title": "Neuer Titel",
                "issue_description": "Text",
                "answer_text": "Antwort",
                "code_question": "Frage",
            },
        )
        case.refresh_from_db()
        self.assertEqual(case.issue_title, "Neuer Titel")
        self.assertIsNotNone(case.edited_at)
        response = self.client.post(reverse("web:support_action", args=[case.pk, "antwort"]))
        proposal = Proposal.objects.get()
        self.assertRedirects(response, reverse("web:proposal", args=[proposal.pk]))
        self.assertContains(self.client.get(response.url), "Zum Support-Fall")
        self.assertEqual(
            self.client.post(reverse("web:support_action", args=[case.pk, "x"])).status_code, 404
        )
        self.assertContains(self.client.get(reverse("web:support_cases")), "Neuer Titel")

    def test_failed_start_never_redirects_to_a_foreign_url(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("web:support_start"),
            {"source_urn": "jeeves:mail:999", "next": "https://evil.example"},
        )
        self.assertRedirects(response, reverse("web:support_cases"))

    def test_costs_of_research_count_for_the_case(self):
        case = self.worked_out()
        task = Task.objects.create(
            kind=Task.Kind.RESEARCH,
            name="code-research",
            origin=Task.Origin.USER,
            origin_urn=str(case.urn),
            status=Task.Status.DONE,
            on_behalf_of=self.user,
        )
        AiCall.objects.create(
            provider="anthropic",
            model="m",
            requested_model="m",
            kind=AiCall.Kind.AGENT,
            status=AiCall.Status.OK,
            run_urn=str(task.urn),
            cost_eur=Decimal("0.5"),
        )
        costs = support.costs(case)
        self.assertEqual(costs["research"], Decimal("0.5"))
        self.assertEqual(costs["total"], costs["analysis"] + Decimal("0.5"))
