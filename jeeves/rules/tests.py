from django.core.exceptions import ValidationError
from django.test import TestCase

from jeeves.rules.engine import Facts, active_rules, decide, evaluate
from jeeves.rules.models import Rule


def facts(**kw):
    base = {
        "skill": "triage",
        "status": "ok",
        "inputs": {"mailbox": "info@x.de"},
        "result": {"kind": "rechnung"},
        "confidence": 0.9,
    }
    base.update(kw)
    return Facts(**base)


class RuleSchemaTests(TestCase):
    def test_invalid_rule_is_not_stored(self):
        with self.assertRaises(ValidationError):
            Rule.objects.create(name="x", effect={"category": "Z"})
        with self.assertRaises(ValidationError):
            Rule.objects.create(name="x", conditions=[{"field": "prompt", "op": "eq"}])


class EngineContract:
    """The rule contract (ADR 0023), run against both entry points (ADR 0118)."""

    def decide(self, facts, *, default_category):
        raise NotImplementedError

    def test_default_category_without_rules(self):
        self.assertEqual(self.decide(facts(), default_category="B").category, "B")

    def test_most_restrictive_matching_rule_wins(self):
        Rule.objects.create(name="a", effect={"category": "A"})
        Rule.objects.create(
            name="c",
            conditions=[{"field": "result.kind", "op": "eq", "value": "rechnung"}],
            effect={"category": "C"},
        )
        Rule.objects.create(
            name="not matching",
            conditions=[{"field": "input.mailbox", "op": "eq", "value": "other"}],
            effect={"category": "B"},
        )
        decision = self.decide(facts(), default_category="B")
        self.assertEqual(decision.category, "C")
        self.assertEqual(len(decision.rule_ids), 2)

    def test_rule_for_other_skill_and_disabled_rules_are_ignored(self):
        Rule.objects.create(name="o", skill="other", effect={"category": "A"})
        Rule.objects.create(name="d", enabled=False, effect={"category": "A"})
        self.assertEqual(self.decide(facts(), default_category="C").category, "C")

    def test_targets_and_contexts_from_rules_only(self):
        Rule.objects.create(
            name="kigis",
            priority=1,
            effect={"targets": {"mandant": "perculasoft"}, "contexts": ["perculasoft"]},
        )
        Rule.objects.create(name="later", priority=2, effect={"targets": {"mandant": "privat"}})
        decision = self.decide(facts(contexts=("privat",)), default_category="C")
        self.assertEqual(decision.targets, {"mandant": "perculasoft"})
        self.assertEqual(decision.contexts, ["privat", "perculasoft"])

    def test_not_ok_is_always_c(self):
        Rule.objects.create(name="a", effect={"category": "A"})
        self.assertEqual(self.decide(facts(status="unclear"), default_category="A").category, "C")

    def test_operators(self):
        cases = [
            ({"field": "confidence", "op": "lt", "value": 0.5}, False),
            ({"field": "result.kind", "op": "in", "value": ["rechnung", "mahnung"]}, True),
            ({"field": "result.missing", "op": "exists", "value": False}, True),
            ({"field": "input.mailbox", "op": "contains", "value": "@x.de"}, True),
            ({"field": "result.kind", "op": "gt", "value": 3}, False),  # type error -> no match
        ]
        for condition, expected in cases:
            Rule.objects.all().delete()
            Rule.objects.create(name="r", conditions=[condition], effect={"category": "C"})
            matched = bool(self.decide(facts(), default_category="A").rule_ids)
            self.assertEqual(matched, expected, condition)


class DecideTests(EngineContract, TestCase):
    """Loading the active rules: what every run uses."""

    def decide(self, facts, *, default_category):
        return decide(facts, default_category=default_category)


class EvaluateTests(EngineContract, TestCase):
    """An explicit ordered rule set: what a simulation uses."""

    def decide(self, facts, *, default_category):
        # Every stored rule, disabled and foreign ones included: evaluate passes them over.
        rules = list(Rule.objects.order_by("priority", "id"))
        return evaluate(rules, facts, default_category=default_category)

    def test_unsaved_candidate_rules_are_evaluated_in_the_given_order(self):
        first = Rule(name="first", priority=5, effect={"targets": {"project": "a"}})
        second = Rule(name="second", priority=1, effect={"targets": {"project": "b"}})
        decision = evaluate([first, second], facts(), default_category="C")
        self.assertEqual(decision.targets, {"project": "a"})
        self.assertFalse(Rule.objects.exists())

    def test_active_rules_skip_disabled_and_foreign_rules(self):
        Rule.objects.create(name="o", skill="other", effect={"category": "A"})
        Rule.objects.create(name="d", enabled=False, effect={"category": "A"})
        mine = Rule.objects.create(name="m", skill="triage", effect={"category": "B"})
        self.assertEqual(active_rules("triage"), [mine])
