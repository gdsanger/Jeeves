"""Evaluate rules into a decision: approval category, targets and contexts.

Only this module decides category and targets (CLAUDE.md, "Agents judge, code applies").
Model output may be *read* by conditions (e.g. a classification in ``result``), but it can never
become a target value: targets come only from rule effects.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Rule

ORDER = {"A": 0, "B": 1, "C": 2}
_MISSING = object()


@dataclass(frozen=True)
class Facts:
    skill: str
    status: str
    inputs: dict
    result: dict | None
    confidence: float | None
    contexts: tuple[str, ...] = ()


@dataclass
class Decision:
    category: str
    targets: dict = field(default_factory=dict)
    contexts: list[str] = field(default_factory=list)
    rule_ids: list[int] = field(default_factory=list)


def _lookup(facts: Facts, path: str):
    head, _, rest = path.partition(".")
    root = {
        "input": facts.inputs,
        "result": facts.result or {},
        "context": list(facts.contexts),
        "status": facts.status,
        "confidence": facts.confidence,
    }.get(head, _MISSING)
    for part in rest.split(".") if rest else []:
        if isinstance(root, dict) and part in root:
            root = root[part]
        else:
            return _MISSING
    return root


def _matches(condition: dict, facts: Facts) -> bool:
    actual = _lookup(facts, condition["field"])
    op, expected = condition["op"], condition.get("value")
    if op == "exists":
        return (actual is not _MISSING and actual is not None) == bool(
            expected if expected is not None else True
        )
    if actual is _MISSING:
        return False
    try:
        if op == "eq":
            return actual == expected
        if op == "ne":
            return actual != expected
        if op == "in":
            return actual in (expected or [])
        if op == "not_in":
            return actual not in (expected or [])
        if op == "contains":
            return expected in actual
        if op == "lt":
            return actual is not None and actual < expected
        if op == "gt":
            return actual is not None and actual > expected
    except TypeError:
        return False
    return False


def active_rules(skill: str) -> list[Rule]:
    """The enabled rules that apply to ``skill``, in evaluation order."""
    return list(
        Rule.objects.filter(enabled=True, skill__in=["*", skill]).order_by("priority", "id")
    )


def evaluate(rules, facts: Facts, *, default_category: str) -> Decision:
    """Apply an explicit, ordered rule set (ADR 0118). Rules that are disabled or meant for
    another skill are passed over, as when they are loaded. Reads nothing from the database,
    so a candidate rule set can be evaluated without being stored or active. The most
    restrictive category wins; without a matching rule that sets one, the skill's own category
    applies. Anything but ``ok`` is always C."""
    decision = Decision(category=default_category, contexts=list(facts.contexts))
    categories = []
    for rule in rules:
        if not rule.enabled or rule.skill not in ("*", facts.skill):
            continue
        if all(_matches(c, facts) for c in rule.conditions):
            decision.rule_ids.append(rule.id)
            effect = rule.effect
            if "category" in effect:
                categories.append(effect["category"])
            for key, value in (effect.get("targets") or {}).items():
                decision.targets.setdefault(key, value)  # higher priority wins
            for ctx in effect.get("contexts") or []:
                if ctx not in decision.contexts:
                    decision.contexts.append(ctx)
    if categories:
        decision.category = max(categories, key=ORDER.__getitem__)
    if facts.status != "ok":
        decision.category = "C"
    return decision


def decide(facts: Facts, *, default_category: str) -> Decision:
    """Apply the active rules for the facts' skill (``evaluate`` over ``active_rules``)."""
    return evaluate(active_rules(facts.skill), facts, default_category=default_category)
