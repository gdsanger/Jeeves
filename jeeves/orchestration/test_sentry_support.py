"""A Sentry analysis taken over as a support case, optionally with code research (ADR 0093)."""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from jeeves.agents import code_research
from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import ActionExecution, Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.orchestration import sentry, support
from jeeves.orchestration.models import SupportCase, SupportCaseMessage, Task
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.test_support import GOOD, SupportBase, envelope
from jeeves.orchestration.tests import Jobs
from jeeves.skills.models import SkillRun

ANALYSIS = {
    "title": "Unobserved NavigationException in Documents.OnParametersSetAsync",
    "description": "## Fehler\nNavigationException in Documents.razor Zeile 120.\n"
    "## Analyse\nHypothese (Konfidenz: mittel): NavigateTo in OnParametersSetAsync.",
    "product": "Agira",
}
INPUTS = {
    "sentry_issue": "DOCUMET-PORTAL-3S",
    "title": "NavigationException",
    "sentry_project": "documet-portal",
    "sentry_culprit": "Documents.OnParametersSetAsync",
    "sentry_url": "https://isartec.sentry.io/issues/123/",
}


class SentrySupportBase(SupportBase):
    def sentry_proposal(self, status=Proposal.Status.PENDING, result=ANALYSIS):
        run = SkillRun.objects.create(
            task_urn="jeeves:task:1",
            skill=sentry.SKILL,
            status="ok",
            inputs=INPUTS,
            result=result,
            on_behalf_of=self.user,
        )
        return Proposal.objects.create(
            skill=sentry.SKILL,
            run_urn=str(run.urn),
            category="C",
            title="NavigationException",
            actions=[],
            status=status,
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def take_over(
        self, proposal, *, research=False, result=GOOD, research_fake=None, resolve=False
    ):
        return self.take_over_outcome(
            proposal,
            research=research,
            result=result,
            research_fake=research_fake,
            resolve=resolve,
        ).case

    def take_over_outcome(
        self, proposal, *, research=False, result=GOOD, research_fake=None, resolve=False
    ):
        fake = research_fake or (lambda **kw: code_research.Outcome("ok", result={}))
        with (
            Jobs(self) as q,
            override_provider("fake", SequenceProvider([envelope(result)])),
            mock.patch.object(support.code_research, "research", fake),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                outcome = sentry.take_over(
                    proposal, by_user=self.user, research=research, resolve=resolve
                )
            q.drain()
        outcome.case.refresh_from_db()
        return outcome


class TakeOverTests(SentrySupportBase):
    def test_case_carries_sentry_data_and_analysis_and_the_proposal_closes(self):
        proposal = self.sentry_proposal()
        case = self.take_over(proposal)
        self.assertEqual(case.origin, SupportCase.Origin.SENTRY)
        self.assertEqual(case.sentry_issue, "DOCUMET-PORTAL-3S")
        self.assertEqual(case.product, "Agira")
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertIn("Sentry-Fehler DOCUMET-PORTAL-3S: NavigationException", case.request_text)
        self.assertIn("Stelle laut Sentry: Documents.OnParametersSetAsync", case.request_text)
        self.assertIn("Link: https://isartec.sentry.io/issues/123/", case.request_text)
        self.assertIn("Hypothesen, im Code zu prüfen", case.request_text)
        self.assertIn("Documents.razor Zeile 120", case.request_text)
        analysis = Task.objects.get(name="support")
        self.assertEqual(analysis.inputs["product"], "Agira")
        self.assertNotIn("source_urn", analysis.inputs)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.REJECTED)
        self.assertEqual(proposal.decision_note, f"Als Support-Fall übernommen: {case.urn}")
        # No research without the person asking for it.
        self.assertEqual(case.research, "")
        self.assertFalse(Task.objects.filter(kind=Task.Kind.RESEARCH).exists())

    def test_an_unclear_proposal_without_analysis_still_becomes_a_case(self):
        case = self.take_over(self.sentry_proposal(Proposal.Status.UNCLEAR, result=None))
        self.assertIn("Sentry-Fehler DOCUMET-PORTAL-3S", case.request_text)
        self.assertNotIn("Erste Analyse", case.request_text)
        self.assertEqual(case.product, "Agira")  # from the support skill, nothing was named

    def test_one_open_case_per_sentry_issue_and_decided_proposals_are_refused(self):
        first = self.sentry_proposal()
        case = self.take_over(first)
        with self.assertRaises(OfferError) as ctx:
            sentry.take_over(first, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "decided")
        again = self.take_over(self.sentry_proposal())
        self.assertEqual(again.pk, case.pk)
        self.assertEqual(SupportCase.objects.count(), 1)

    def test_only_sentry_proposals(self):
        other = Proposal.objects.create(
            skill="mail-to-agira-issue",
            run_urn="jeeves:run:999",
            category="C",
            title="x",
            actions=[],
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.assertFalse(sentry.can_take_over(other))
        with self.assertRaises(OfferError) as ctx:
            sentry.take_over(other, by_user=self.user)
        self.assertEqual(ctx.exception.reason, "not_sentry")


class FakeClient:
    def __init__(self, result):
        self.result, self.calls = result, []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return self.result


class ResolveTests(SentrySupportBase):
    def sentry_connection(self, properties=("organizationSlug", "issueId", "status")):
        conn = Connection.objects.create(
            name="Sentry", slug="sentry", kind="mcp", config={"organization": "isartec"}
        )
        schema = {"type": "object", "properties": {p: {"type": "string"} for p in properties}}
        sync_tools(conn, [ToolSpec("update_issue", input_schema=schema)], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(name="update_issue"), "write", by_user=self.user)
        return conn

    def test_the_click_resolves_the_issue_in_sentry_with_code_built_arguments(self):
        self.sentry_connection()
        self.assertTrue(sentry.resolve_offered())
        client = FakeClient(ToolResult(is_error=False, texts=["ok"], structured=None))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = self.take_over_outcome(self.sentry_proposal(), resolve=True)
        self.assertTrue(outcome.resolved)
        self.assertEqual(
            client.calls,
            [
                (
                    "update_issue",
                    {
                        "issueId": "DOCUMET-PORTAL-3S",
                        "status": "resolved",
                        "organizationSlug": "isartec",
                    },
                )
            ],
        )
        resolution = outcome.resolution
        self.assertEqual((resolution.skill, resolution.category), ("sentry-resolve", "C"))
        self.assertEqual(resolution.run_urn, str(outcome.case.urn))
        self.assertEqual(resolution.decided_by, self.user)
        self.assertEqual(ActionExecution.objects.filter(proposal=resolution).count(), 1)

    def test_no_resolve_without_the_tick_or_without_a_write_tool(self):
        client = FakeClient(ToolResult(is_error=False, texts=["ok"], structured=None))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = self.take_over_outcome(self.sentry_proposal())
        self.assertIsNone(outcome.resolution)
        self.assertFalse(sentry.resolve_offered())
        with self.assertRaises(OfferError):
            sentry.resolve_in_sentry("DOCUMET-PORTAL-3S", outcome.case, by_user=self.user)
        self.assertEqual(client.calls, [])

    def test_a_tool_without_the_expected_arguments_is_not_offered(self):
        self.sentry_connection(properties=("issueUrl",))
        self.assertFalse(sentry.resolve_offered())

    def test_a_failed_write_stays_visible_and_the_case_exists(self):
        self.sentry_connection()
        client = FakeClient(ToolResult(is_error=True, texts=["forbidden"], structured=None))
        with mock.patch("jeeves.connections.tools.client_for", return_value=client):
            outcome = self.take_over_outcome(self.sentry_proposal(), resolve=True)
        self.assertFalse(outcome.resolved)
        self.assertIsNotNone(outcome.resolution)
        self.assertEqual(outcome.case.status, SupportCase.Status.READY)


class ResearchOnReadyTests(SentrySupportBase):
    def test_research_starts_once_after_the_analysis(self):
        self.rule(github_repo="gdsanger/Agira", agira_project=4, agira_type=2)
        self.github()
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return code_research.Outcome(
                "ok", result={"answer": "In Documents.razor fehlt await."}, cost_eur=Decimal("1")
            )

        case = self.take_over(self.sentry_proposal(), research=True, research_fake=fake)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["repo"], "gdsanger/Agira")
        self.assertEqual(calls[0]["question"], GOOD["code_question"])
        self.assertIn("Documents.razor Zeile 120", calls[0]["case_text"])
        self.assertEqual(case.research, SupportCase.Research.DONE)
        self.assertFalse(case.research_on_ready)
        # "Neu ausarbeiten" afterwards starts no second research.
        with (
            Jobs(self) as q,
            override_provider("fake", SequenceProvider([envelope(GOOD)])),
            mock.patch.object(support.code_research, "research", fake),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                support.reanalyse(case, by_user=self.user)
            q.drain()
        self.assertEqual(len(calls), 1)

    def test_without_a_question_code_asks_a_fixed_one(self):
        self.rule(github_repo="gdsanger/Agira")
        self.github()
        calls = []

        def fake(**kwargs):
            calls.append(kwargs)
            return code_research.Outcome("ok", result={})

        case = self.take_over(
            self.sentry_proposal(),
            research=True,
            result={**GOOD, "code_question": "", "needs_code_research": False},
            research_fake=fake,
        )
        self.assertEqual(calls[0]["question"], support.RESEARCH_FALLBACK_QUESTION)
        self.assertEqual(case.code_question, support.RESEARCH_FALLBACK_QUESTION)

    def test_without_a_rule_the_case_says_why(self):
        case = self.take_over(self.sentry_proposal(), research=True)
        self.assertEqual(case.status, SupportCase.Status.READY)
        self.assertFalse(case.research_on_ready)
        self.assertFalse(Task.objects.filter(kind=Task.Kind.RESEARCH).exists())
        message = SupportCaseMessage.objects.get(case=case)
        self.assertEqual(message.role, SupportCaseMessage.Role.JEEVES)
        self.assertIn("Code-Recherche habe ich nicht gestartet", message.text)
        self.assertIn("Regel", message.text)


class PageTests(SentrySupportBase):
    def test_buttons_on_the_proposal_page_lead_to_the_case(self):
        proposal = self.sentry_proposal()
        self.client.force_login(self.user)
        url = reverse("web:proposal_take_over", args=[proposal.pk])
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn(url, page)
        self.assertIn("Als Support-Fall übernehmen", page)
        self.assertNotIn("und Code recherchieren", page)  # research not set up
        self.assertNotIn('name="resolve"', page)  # Sentry write tool not classified
        self.github()
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertIn("und Code recherchieren", page)
        with Jobs(self):
            response = self.client.post(url, {"research": "1"})
        case = SupportCase.objects.get()
        self.assertRedirects(
            response, reverse("web:support_case", args=[case.pk]), fetch_redirect_response=False
        )
        self.assertTrue(case.research_on_ready)
        page = self.client.get(reverse("web:support_case", args=[case.pk])).content.decode()
        self.assertIn("DOCUMET-PORTAL-3S", page)
        page = self.client.get(reverse("web:proposal", args=[proposal.pk])).content.decode()
        self.assertNotIn(url, page)
