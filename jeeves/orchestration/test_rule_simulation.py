import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.orchestration import decisions
from jeeves.orchestration import rule_simulation as simulation
from jeeves.orchestration.models import RuleSimulation
from jeeves.rules.models import Rule
from jeeves.skills.models import SkillRun

SKILL = "mail-reply-draft"  # category C in its jeeves.yaml

CANDIDATE = [
    {
        "name": "Antworten an info@ automatisch",
        "skill": SKILL,
        "priority": 10,
        "enabled": True,
        "conditions": [{"field": "input.mailbox", "op": "eq", "value": "info@x.de"}],
        "effect": {"category": "A", "targets": {"project": "support"}},
    }
]


class RuleSimulationTests(TestCase):
    """Simulating a candidate rule set (ADR 0118)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.now = timezone.now()

    def run_(self, inputs, *, status=SkillRun.Status.OK, result=None):
        return SkillRun.objects.create(
            skill=SKILL,
            skill_version="1.0",
            status=status,
            inputs=inputs,
            result={"kind": "antwort"} if result is None else result,
            confidence=0.9,
            task_urn="jeeves:task:1",
            on_behalf_of=self.user,
            finished_at=self.now,
        )

    def fixture(self):
        """Ten cases, two of them without the input the rules need."""
        runs = [self.run_({"mailbox": "info@x.de"}) for _ in range(5)]
        runs += [self.run_({"mailbox": "ca@x.de"}) for _ in range(3)]
        runs += [self.run_({"other": 1}) for _ in range(2)]
        return runs

    def test_ten_cases_two_missing_inputs_eight_comparable_two_skipped(self):
        self.fixture()
        self.run_({"mailbox": "info@x.de"}, status=SkillRun.Status.ERROR)  # no rules evaluated
        sim = simulation.preview(SKILL, json.dumps(CANDIDATE), days=30, user=self.user)
        result = sim.result
        self.assertEqual(result["cases"], 10)
        self.assertEqual(result["comparable"], 8)
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["missing"], [["input.mailbox", 2]])
        self.assertEqual(result["coverage"], 80)

    def test_a_newly_automatic_action_is_highlighted_and_conflicts_with_a_rejection(self):
        runs = self.fixture()
        proposal = Proposal.objects.create(
            skill=SKILL,
            run_urn=str(runs[0].urn),
            category="C",
            status=Proposal.Status.REJECTED,
            title="x",
            actions=[{"name": "reply"}],
            fingerprint="f",
            on_behalf_of=self.user,
            decided_by=self.user,
            decided_at=self.now,
        )
        decisions.rebuild_recent()
        result = simulation.preview(SKILL, CANDIDATE, days=30, user=self.user).result
        self.assertEqual(result["changes"]["newly_automatic"], 5)
        self.assertEqual(result["changes"]["category"], 5)
        self.assertEqual(result["changes"]["targets"], 5)
        self.assertEqual(result["transitions"], [["C→A", 5]])
        self.assertEqual(result["changes"]["conflicts"], 1)
        conflict = next(c for c in result["samples"] if c["conflict"])
        self.assertEqual(conflict["proposal"], proposal.pk)
        self.client.force_login(self.user)
        page = self.client.get(
            reverse("web:rule_simulation", args=[RuleSimulation.objects.get().pk])
        )
        self.assertContains(page, "neu automatisch")
        self.assertContains(page, "Konflikt")

    def test_simulation_calls_no_provider_or_tool_and_changes_nothing_live(self):
        self.fixture()
        active = Rule.objects.create(name="aktiv", skill=SKILL, effect={"category": "B"})
        before = list(Rule.objects.values())
        with (
            mock.patch("jeeves.ai.gateway._call", side_effect=AssertionError),
            mock.patch("jeeves.connections.tools.call_tool", side_effect=AssertionError),
        ):
            result = simulation.preview(SKILL, CANDIDATE, days=30, user=self.user).result
        self.assertEqual(list(Rule.objects.values()), before)
        self.assertEqual(Rule.objects.count(), 1)
        self.assertFalse(Proposal.objects.exists())
        # The candidate replaces the whole set: without the B rule the rest falls back to C.
        self.assertEqual(result["transitions"], [["B→A", 5], ["B→C", 3]])
        self.assertTrue(active.enabled)

    def test_the_preview_is_bound_to_candidate_and_active_rules(self):
        self.fixture()
        sim = simulation.preview(SKILL, CANDIDATE, days=30, user=self.user)
        self.assertTrue(simulation.is_fresh(sim))
        self.assertTrue(simulation.is_fresh(sim, json.dumps(CANDIDATE)))
        changed = [dict(CANDIDATE[0], priority=11)]
        self.assertFalse(simulation.is_fresh(sim, json.dumps(changed)))
        rule = Rule.objects.create(name="neu", skill=SKILL, effect={"category": "B"})
        self.assertFalse(simulation.is_fresh(sim))
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:rule_simulation", args=[sim.pk]))
        self.assertContains(page, "Veraltet")
        self.assertNotContains(page, "Neu automatisch (A)")
        rule.delete()
        self.assertTrue(simulation.is_fresh(sim))

    def test_an_invalid_candidate_is_refused_with_reasons(self):
        bad = [{"name": "x", "effect": {"category": "Z"}}, {"skill": "other", "effect": {}}]
        with self.assertRaises(simulation.SimulationError) as caught:
            simulation.parse_candidate(SKILL, bad)
        self.assertEqual(len(caught.exception.details), 2)
        self.client.force_login(self.user)
        page = self.client.post(
            reverse("web:rule_simulation_run"),
            {"skill": SKILL, "candidate": "nicht json", "days": "30"},
        )
        self.assertEqual(page.status_code, 400)
        self.assertFalse(RuleSimulation.objects.exists())

    def test_the_start_page_loads_the_active_rules_as_candidate(self):
        Rule.objects.create(name="aktiv", skill=SKILL, effect={"category": "B"})
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:rule_simulation_start") + f"?skill={SKILL}")
        self.assertContains(page, "aktiv")
        response = self.client.post(
            reverse("web:rule_simulation_run"),
            {"skill": SKILL, "candidate": json.dumps(CANDIDATE), "days": "7"},
        )
        sim = RuleSimulation.objects.get()
        self.assertRedirects(response, reverse("web:rule_simulation", args=[sim.pk]))
        self.assertEqual(sim.days, 7)
