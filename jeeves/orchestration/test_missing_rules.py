"""A proposal that only lacks a rule target stays visible and can be saved (ADR 0139)."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.orchestration import missing_rules
from jeeves.orchestration.models import Task
from jeeves.orchestration.service import OfferError
from jeeves.skills.models import SkillRun

SKILL = "mail-to-agira-issue"


class MissingRuleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("christian", password="pw")
        self.run = SkillRun.objects.create(
            task_urn="jeeves:task:1",
            skill=SKILL,
            status="error",
            error_type="missing_rule_target",
            inputs={"mail_urn": "jeeves:mail:7"},
            result={"title": "Phönix: Module fehlen", "description": "…", "product": "Phoenix"},
            on_behalf_of=self.user,
        )
        self.proposal = self.make(Proposal.Status.FOLDED)
        self.client.force_login(self.user)

    def make(self, status, run=None):
        return Proposal.objects.create(
            skill=SKILL,
            run_urn=str((run or self.run).urn),
            category="C",
            title="Phönix: Module fehlen",
            summary="No rule provides target 'agira_project'.",
            actions=[],
            status=status,
            on_behalf_of=self.user,
            expires_at=timezone.now() + timedelta(days=7),
        )

    def test_folded_proposal_shows_the_card_with_a_prefilled_rule(self):
        page = self.client.get(reverse("web:proposal", args=[self.proposal.pk]))
        html = page.content.decode()
        self.assertIn("Regel fehlt", html)
        self.assertIn(reverse("web:proposal_missing_rule_reanalyse", args=[self.proposal.pk]), html)
        initial = self.client.get(page.context["rule_add_url"]).context["adminform"].form.initial
        self.assertEqual(initial["skill"], SKILL)
        self.assertEqual(
            initial["conditions"], [{"field": "result.product", "op": "eq", "value": "Phoenix"}]
        )
        self.assertEqual(initial["effect"], {"targets": {"agira_project": 0, "agira_type": 0}})

    def test_reanalyse_a_folded_proposal_once(self):
        with mock.patch("jeeves.orchestration.service.async_task"):
            task = missing_rules.reanalyse(self.proposal, by_user=self.user)
        self.assertEqual((task.kind, task.name), (Task.Kind.SKILL, SKILL))
        self.assertEqual(task.inputs, {"mail_urn": "jeeves:mail:7"})
        self.assertEqual(task.origin_urn, str(self.proposal.urn))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, Proposal.Status.FOLDED)
        self.assertFalse(missing_rules.reanalyse_offered(self.proposal))
        with self.assertRaises(OfferError):
            missing_rules.reanalyse(self.proposal, by_user=self.user)

    def test_reanalyse_closes_an_open_proposal(self):
        proposal = self.make(Proposal.Status.UNCLEAR)
        with mock.patch("jeeves.orchestration.service.async_task"):
            response = self.client.post(
                reverse("web:proposal_missing_rule_reanalyse", args=[proposal.pk])
            )
        self.assertRedirects(response, reverse("web:inbox"), fetch_redirect_response=False)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, Proposal.Status.DISMISSED)
        self.assertTrue(Task.objects.filter(origin_urn=str(proposal.urn)).exists())

    def test_other_unclear_runs_are_no_missing_rule(self):
        self.run.error_type = "unknown_tool"
        self.run.save()
        self.assertIsNone(missing_rules.of(self.proposal))
        page = self.client.get(reverse("web:proposal", args=[self.proposal.pk]))
        self.assertNotIn("Regel fehlt", page.content.decode())

    def test_without_a_product_the_rule_has_no_condition(self):
        self.run.result = {"title": "x", "description": "y", "product": ""}
        self.run.save()
        self.assertEqual(missing_rules.of(self.proposal).condition_field, "")
