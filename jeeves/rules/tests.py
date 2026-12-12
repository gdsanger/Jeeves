from django.core.exceptions import ValidationError
from django.test import TestCase

from jeeves.rules.engine import Facts, decide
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


class EngineTests(TestCase):
    def test_default_category_without_rules(self):
        self.assertEqual(decide(facts(), default_category="B").category, "B")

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
        decision = decide(facts(), default_category="B")
        self.assertEqual(decision.category, "C")
        self.assertEqual(len(decision.rule_ids), 2)

    def test_rule_for_other_skill_and_disabled_rules_are_ignored(self):
        Rule.objects.create(name="o", skill="other", effect={"category": "A"})
        Rule.objects.create(name="d", enabled=False, effect={"category": "A"})
        self.assertEqual(decide(facts(), default_category="C").category, "C")

    def test_targets_and_contexts_from_rules_only(self):
        Rule.objects.create(
            name="kigis",
            priority=1,
            effect={"targets": {"mandant": "perculasoft"}, "contexts": ["perculasoft"]},
        )
        Rule.objects.create(name="later", priority=2, effect={"targets": {"mandant": "privat"}})
        decision = decide(facts(contexts=("privat",)), default_category="C")
        self.assertEqual(decision.targets, {"mandant": "perculasoft"})
        self.assertEqual(decision.contexts, ["privat", "perculasoft"])

    def test_not_ok_is_always_c(self):
        Rule.objects.create(name="a", effect={"category": "A"})
        self.assertEqual(decide(facts(status="unclear"), default_category="A").category, "C")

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
            matched = bool(decide(facts(), default_category="A").rule_ids)
            self.assertEqual(matched, expected, condition)
