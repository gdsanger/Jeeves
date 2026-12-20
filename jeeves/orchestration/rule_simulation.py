"""Simulate a rule change for one skill against its stored runs (ADR 0118).

Read-only towards everything live: the simulation rebuilds ``Facts`` from stored skill runs
(inputs, result, confidence, status, contexts), evaluates the active rules and a candidate rule
set through ``jeeves.rules.engine.evaluate`` with identical facts, and stores only the preview
(``RuleSimulation``). It calls no provider and no business tool, creates no proposal and
changes no rule. Activating a candidate stays separate (admin, support rules).

- **Cases**: finished runs of the skill in the window whose rules were evaluated (status ok or
  unclear). A case is **skipped** when a fact the rules need is missing from the stored run: a
  referenced ``input.*`` path (except for ``exists``), or the result of an ok run. Skipped cases
  are reported with the missing fact; they are never guessed.
- **Per comparable case**: category change, target changes, and whether an action becomes
  automatic (category A where it was not). A newly automatic case whose recorded human decision
  (ADR 0116) was an edit or a rejection is a **conflict**.
- **Contexts** come from the stored run and may already hold contexts a rule added; the report
  says so.
- **Binding**: the preview stores a hash of the candidate and of the active rules. If either
  changes, ``is_fresh`` is false and the diff is not shown until computed again.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from jeeves.rules.engine import Facts, active_rules, evaluate
from jeeves.rules.models import Rule
from jeeves.skills.definition import SkillInvalid, load
from jeeves.skills.models import SkillRun

from .models import Decision, RuleSimulation

WINDOWS = (7, 30, 90)
MAX_CASES = 500
SAMPLES = 10
RULE_FIELDS = ("name", "skill", "priority", "enabled", "conditions", "effect")
CONFLICTING = (Decision.Outcome.EDITED, Decision.Outcome.REJECTED)


class SimulationError(Exception):
    def __init__(self, message: str, *, reason: str, details=None):
        super().__init__(message)
        self.reason = reason
        self.details = details or []


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(value) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def rule_data(rule: Rule) -> dict:
    data = {name: getattr(rule, name) for name in RULE_FIELDS}
    data["id"] = rule.id
    return data


def active_set(skill: str) -> list[dict]:
    return [rule_data(rule) for rule in active_rules(skill)]


def active_hash(skill: str) -> str:
    return _hash(active_set(skill))


def parse_candidate(skill: str, text_or_list) -> list[Rule]:
    """Unsaved ``Rule`` objects from the candidate (JSON list), validated like stored rules
    and in the given order. Never saved."""
    data = text_or_list
    if isinstance(text_or_list, str):
        try:
            data = json.loads(text_or_list or "[]")
        except json.JSONDecodeError as exc:
            raise SimulationError(str(exc), reason="json") from exc
    if not isinstance(data, list):
        raise SimulationError("A rule set is a list.", reason="not_a_list")
    rules, problems = [], []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            problems.append(f"{index + 1}: kein Objekt")
            continue
        unknown = set(item) - set(RULE_FIELDS) - {"id"}
        if unknown:
            problems.append(f"{index + 1}: unbekannte Felder {', '.join(sorted(unknown))}")
            continue
        rule = Rule(
            id=item.get("id"),
            name=str(item.get("name") or f"Kandidat {index + 1}")[:200],
            skill=str(item.get("skill") or skill),
            priority=int(item.get("priority", 100)),
            enabled=bool(item.get("enabled", True)),
            conditions=item.get("conditions") or [],
            effect=item.get("effect") or {},
        )
        try:
            rule.clean()
        except ValidationError as exc:
            problems.append(f"{index + 1}: {'; '.join(exc.messages)}")
            continue
        if rule.skill not in ("*", skill):
            problems.append(f"{index + 1}: gilt für einen anderen Skill ({rule.skill})")
            continue
        rules.append(rule)
    if problems:
        raise SimulationError("Invalid candidate.", reason="invalid", details=problems)
    return rules


def _needed_inputs(rule_sets) -> set[str]:
    paths = set()
    for rules in rule_sets:
        for rule in rules:
            for condition in rule.conditions:
                if condition["field"].startswith("input.") and condition["op"] != "exists":
                    paths.add(condition["field"])
    return paths


def _has(inputs: dict, path: str) -> bool:
    node = inputs
    for part in path.split(".")[1:]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _facts(run: SkillRun) -> Facts:
    return Facts(
        skill=run.skill,
        status=run.status,
        inputs=run.inputs or {},
        result=run.result,
        confidence=run.confidence,
        contexts=tuple(run.contexts or ()),
    )


def _outcome(decision) -> dict:
    return {
        "category": decision.category,
        "targets": decision.targets,
        "rules": [r for r in decision.rule_ids if r is not None],
    }


def simulate(skill: str, candidate: list[Rule], *, days: int, user, now=None) -> dict:
    """Compare the active rules with ``candidate`` on the stored runs of ``skill``."""
    now = now or timezone.now()
    try:
        default_category = load(skill).category
    except SkillInvalid as exc:
        raise SimulationError("Unknown skill.", reason="unknown_skill") from exc
    current = active_rules(skill)
    needed = _needed_inputs([current, candidate])
    proposal_of = {}
    runs = list(
        SkillRun.objects.filter(
            skill=skill,
            on_behalf_of=user,
            status__in=(SkillRun.Status.OK, SkillRun.Status.UNCLEAR),
            finished_at__gte=now - timedelta(days=days),
            finished_at__lte=now,
        ).order_by("-finished_at", "-pk")[:MAX_CASES]
    )
    for decision in Decision.objects.filter(run_urn__in=[str(r.urn) for r in runs]):
        proposal_of[decision.run_urn] = decision
    comparable = skipped = 0
    missing: dict[str, int] = {}
    changes = {"category": 0, "targets": 0, "newly_automatic": 0, "conflicts": 0}
    transitions: dict[str, int] = {}
    samples = []
    skipped_samples = []
    for run in runs:
        absent = [path for path in sorted(needed) if not _has(run.inputs or {}, path)]
        if run.status == SkillRun.Status.OK and run.result is None:
            absent.append("result")
        if absent:
            skipped += 1
            for path in absent:
                missing[path] = missing.get(path, 0) + 1
            if len(skipped_samples) < SAMPLES:
                skipped_samples.append({"run": run.pk, "missing": absent})
            continue
        comparable += 1
        facts = _facts(run)
        before = _outcome(evaluate(current, facts, default_category=default_category))
        after = _outcome(evaluate(candidate, facts, default_category=default_category))
        category_changed = before["category"] != after["category"]
        targets_changed = before["targets"] != after["targets"]
        newly_automatic = after["category"] == "A" and before["category"] != "A"
        recorded = proposal_of.get(str(run.urn))
        conflict = bool(newly_automatic and recorded and recorded.outcome in CONFLICTING)
        if category_changed:
            changes["category"] += 1
            key = f"{before['category']}→{after['category']}"
            transitions[key] = transitions.get(key, 0) + 1
        changes["targets"] += targets_changed
        changes["newly_automatic"] += newly_automatic
        changes["conflicts"] += conflict
        if (category_changed or targets_changed) and len(samples) < SAMPLES or conflict:
            samples.append(
                {
                    "run": run.pk,
                    "when": run.finished_at.isoformat(),
                    "title": run.title,
                    "before": before,
                    "after": after,
                    "newly_automatic": newly_automatic,
                    "conflict": conflict,
                    "recorded": recorded.outcome if recorded else "",
                    "proposal": recorded.proposal_id if recorded else None,
                }
            )
    total = comparable + skipped
    return {
        "cases": total,
        "comparable": comparable,
        "skipped": skipped,
        "coverage": round(100 * comparable / total) if total else None,
        "missing": [list(item) for item in sorted(missing.items())],
        "changes": changes,
        "transitions": [list(item) for item in sorted(transitions.items())],
        "samples": samples[: SAMPLES + changes["conflicts"]],
        "skipped_samples": skipped_samples,
        "default_category": default_category,
        "contexts_note": True,
    }


def preview(skill: str, candidate_text, *, days: int, user, now=None) -> RuleSimulation:
    """Compute and store a preview. Nothing live is touched."""
    days = days if days in WINDOWS else 30
    candidate = parse_candidate(skill, candidate_text)
    data = [rule_data(rule) for rule in candidate]
    result = simulate(skill, candidate, days=days, user=user, now=now)
    return RuleSimulation.objects.create(
        on_behalf_of=user,
        skill=skill,
        days=days,
        candidate=data,
        candidate_hash=_hash(data),
        active_hash=active_hash(skill),
        result=result,
    )


def is_fresh(simulation: RuleSimulation, candidate_text=None) -> bool:
    """True while neither the active rules nor (if given) the candidate changed."""
    if simulation.active_hash != active_hash(simulation.skill):
        return False
    if candidate_text is not None:
        try:
            data = [rule_data(r) for r in parse_candidate(simulation.skill, candidate_text)]
        except SimulationError:
            return False
        return _hash(data) == simulation.candidate_hash
    return True
