"""Repeated choices become reversible rule suggestions (ADR 0127).

Pilot: incoming invoices to KiGis (``incoming-invoice-to-kigis``), keyed by the supplier the
skill read. Code (no model) reads the recorded human decisions (``Decision``, ADR 0116):

- **Comparable decisions** are approvals, edits and rejections by a person in the window
  whose run and version are known and whose run finished ok with the key in its result.
  Approvals by rule, expired, dismissed and folded proposals are left out, and so are
  incomplete records. Decisions are grouped by key value *and* the run's contexts, so a
  private and a business case never count for each other.
- **A pattern** is at least ten comparable decisions with at least 90 % approved unchanged.
  Nine are not enough. Window (90 days), count and share are the person's thresholds
  (``LearningSettings``, set in the app within ``BOUNDS``); without them the defaults
  ``JEEVES_LEARNING_WINDOW_DAYS``, ``_MIN_DECISIONS`` and ``_MIN_AGREEMENT`` apply.
- **The candidate** is one rule in a fixed shape: the key and the contexts as conditions, a
  category as the only effect. It never sets a target. The person may edit it (conditions,
  category); any edit drops the preview.
- **Preview** through ``rule_simulation`` (ADR 0118): the active rules against the active rules
  plus the candidate, over the same window.
- **Accept** writes the rule only on the person's click and only if the constraints hold at
  that moment: a pilot skill, a fresh preview of exactly this candidate against the rules
  active now, the pattern still holding, and, where the preview would have run a case the
  person edited or rejected automatically, the person's explicit confirmation of those
  exceptions. The rules active before are kept with the suggestion.
- **Decline / mute** keep the pattern quiet for the period the person picked. **Revert**
  disables the written rule (the row stays as history) and mutes the pattern; future runs are
  decided by the rules as they were.
- **Monitoring** reads the decisions after activation (ADR 0116/0117): failed executions or
  cases a person still edited or rejected are shown as a regression.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.rules.models import Rule
from jeeves.skills.models import SkillRun

from . import rule_simulation
from .models import Decision, LearnedSuggestion, LearningSettings

PILOTS = {"incoming-invoice-to-kigis": "result.supplier"}
MUTE_DAYS = (30, 90, 180)
EXAMPLES = 10
HUMAN = (Decision.Outcome.APPROVED, Decision.Outcome.EDITED, Decision.Outcome.REJECTED)
RULE_PRIORITY = 50


class LearningError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


# What the person may set. The lower ends keep a learned category-A rule a pattern, not a
# coincidence.
BOUNDS = {"window_days": (14, 365), "min_decisions": (5, 100), "min_agreement": (75, 100)}


@dataclass(frozen=True)
class Thresholds:
    window_days: int
    min_decisions: int
    min_agreement: int  # percent

    @property
    def share(self) -> float:
        return self.min_agreement / 100


def default_thresholds() -> Thresholds:
    return Thresholds(
        window_days=settings.JEEVES_LEARNING_WINDOW_DAYS,
        min_decisions=settings.JEEVES_LEARNING_MIN_DECISIONS,
        min_agreement=round(settings.JEEVES_LEARNING_MIN_AGREEMENT * 100),
    )


def thresholds(user) -> Thresholds:
    """The person's thresholds, or the defaults from the settings."""
    row = LearningSettings.objects.filter(user=user).first()
    if row is None:
        return default_thresholds()
    return Thresholds(row.window_days, row.min_decisions, row.min_agreement)


def configure(
    user, *, window_days: int, min_decisions: int, min_agreement: int, by_user
) -> Thresholds:
    """Set the person's thresholds within ``BOUNDS``. Open suggestions are judged by the new
    ones from now on: one that no longer holds cannot be accepted (``pattern``)."""
    values = {
        "window_days": window_days,
        "min_decisions": min_decisions,
        "min_agreement": min_agreement,
    }
    for name, value in values.items():
        low, high = BOUNDS[name]
        if not isinstance(value, int) or not low <= value <= high:
            raise LearningError(f"{name} out of bounds.", reason="bounds")
    LearningSettings.objects.update_or_create(user=user, defaults=values)
    audit.record(
        action="orchestration.learning_configured",
        on_behalf_of=user,
        actor_user=by_user,
        details=values,
    )
    return Thresholds(**values)


def _key(skill: str, field: str, value: str, contexts: list[str]) -> str:
    raw = json.dumps([skill, field, value, contexts], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _hash(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _value(result, field: str) -> str:
    node = result if isinstance(result, dict) else {}
    for part in field.split(".")[1:]:
        node = node.get(part) if isinstance(node, dict) else None
    return " ".join(node.split())[:300] if isinstance(node, str) else ""


def _groups(user, skill: str, field: str, now, window_days: int) -> dict[tuple, dict]:
    """Comparable decisions of a pilot skill, grouped by key value and contexts."""
    rows = list(
        Decision.objects.filter(
            on_behalf_of=user,
            skill=skill,
            outcome__in=HUMAN,
            link_known=True,
            proposed_at__gte=now - timedelta(days=window_days),
            proposed_at__lte=now,
        )
        .select_related("proposal")
        .order_by("-proposed_at", "-pk")
    )
    runs = {
        str(run.urn): run
        for run in SkillRun.objects.filter(
            on_behalf_of=user, pk__in=[_run_pk(d.run_urn) for d in rows if _run_pk(d.run_urn)]
        )
    }
    groups: dict[tuple, dict] = {}
    for decision in rows:
        run = runs.get(decision.run_urn)
        if run is None or run.status != SkillRun.Status.OK:
            continue
        value = _value(run.result, field)
        if not value:
            continue
        contexts = sorted({c for c in run.contexts or [] if isinstance(c, str)})
        group = groups.setdefault(
            (value, tuple(contexts)),
            {"value": value, "contexts": contexts, "approved": [], "exceptions": []},
        )
        sample = {
            "proposal": decision.proposal_id,
            "title": decision.proposal.title[:200],
            "when": decision.proposed_at.isoformat(),
            "outcome": decision.outcome,
        }
        target = "approved" if decision.outcome == Decision.Outcome.APPROVED else "exceptions"
        group[target].append(sample)
    return groups


def _run_pk(urn: str) -> int | None:
    parts = (urn or "").split(":")
    if len(parts) == 3 and parts[:2] == ["jeeves", "run"] and parts[2].isdigit():
        return int(parts[2])
    return None


def _evidence(group: dict, limits: Thresholds) -> dict | None:
    approved, exceptions = len(group["approved"]), len(group["exceptions"])
    total = approved + exceptions
    if total < limits.min_decisions or approved / total < limits.share:
        return None
    return {
        "decisions": total,
        "approved": approved,
        "agreement": round(100 * approved / total),
        "examples": group["approved"][:EXAMPLES],
        "exceptions": group["exceptions"][:EXAMPLES],
        "window_days": limits.window_days,
    }


def default_candidate(skill: str, field: str, value: str, contexts: list[str]) -> dict:
    conditions = [{"field": field, "op": "eq", "value": value}]
    conditions += [{"field": "context", "op": "contains", "value": c} for c in contexts]
    return {
        "name": f"Gelernt: {value}"[:200],
        "skill": skill,
        "priority": RULE_PRIORITY,
        "enabled": True,
        "conditions": conditions,
        "effect": {"category": "A"},
    }


def detect(user, *, now=None) -> int:
    """Find patterns for the pilot skills; open or refresh their suggestions. Muted, declined
    and reverted ones stay quiet until their period ends; accepted ones are left alone.
    Returns how many suggestions are open afterwards."""
    now = now or timezone.now()
    today = timezone.localdate(now)
    limits = thresholds(user)
    for skill, field in PILOTS.items():
        for group in _groups(user, skill, field, now, limits.window_days).values():
            evidence = _evidence(group, limits)
            if evidence is None:
                continue
            key = _key(skill, field, group["value"], group["contexts"])
            with transaction.atomic():
                row = (
                    LearnedSuggestion.objects.select_for_update()
                    .filter(on_behalf_of=user, key=key)
                    .first()
                )
                if row is None:
                    row = LearnedSuggestion.objects.create(
                        on_behalf_of=user,
                        skill=skill,
                        field=field,
                        value=group["value"],
                        contexts=group["contexts"],
                        key=key,
                        evidence=evidence,
                        evidence_hash=_hash(evidence),
                        candidate=default_candidate(
                            skill, field, group["value"], group["contexts"]
                        ),
                    )
                    audit.record(
                        action="orchestration.learned_suggestion_opened",
                        on_behalf_of=user,
                        object_urn=row.urn,
                        details={"skill": skill, "decisions": evidence["decisions"]},
                    )
                    continue
                if row.status == LearnedSuggestion.Status.ACCEPTED:
                    continue
                if row.status != LearnedSuggestion.Status.OPEN:
                    if row.muted_until and row.muted_until > today:
                        continue
                    row.status, row.muted_until = LearnedSuggestion.Status.OPEN, None
                    row.simulation = None
                row.evidence, row.evidence_hash = evidence, _hash(evidence)
                row.save()
    return LearnedSuggestion.objects.filter(
        on_behalf_of=user, status=LearnedSuggestion.Status.OPEN
    ).count()


def detect_all(*, now=None) -> None:
    """Hourly, after the decisions are rebuilt: every person with decisions on a pilot skill."""
    users = (
        Decision.objects.filter(skill__in=list(PILOTS))
        .values_list("on_behalf_of", flat=True)
        .distinct()
    )
    from django.contrib.auth import get_user_model

    for user in get_user_model().objects.filter(pk__in=list(users)):
        detect(user, now=now)


# --- the person's choices -------------------------------------------------------------------


def get(pk: int, user) -> LearnedSuggestion | None:
    return LearnedSuggestion.objects.filter(pk=pk, on_behalf_of=user).first()


def listing(user):
    return LearnedSuggestion.objects.filter(on_behalf_of=user)


def _record(action: str, row: LearnedSuggestion, *, by_user, details=None) -> None:
    audit.record(
        action=f"orchestration.learned_suggestion_{action}",
        on_behalf_of=row.on_behalf_of,
        actor_user=by_user,
        object_urn=row.urn,
        contexts=list(row.contexts or []),
        details={"skill": row.skill, **(details or {})},
    )


def _check_shape(rule: dict, row: LearnedSuggestion) -> dict:
    """The candidate's fixed shape: this skill, conditions only, a category as the only effect."""
    if not isinstance(rule, dict):
        raise LearningError("A candidate is one rule.", reason="shape")
    if set(rule.get("effect") or {}) != {"category"}:
        raise LearningError("A learned rule only sets a category.", reason="effect")
    if rule.get("skill") != row.skill:
        raise LearningError("A learned rule stays with its skill.", reason="skill")
    try:
        parsed = rule_simulation.parse_candidate(row.skill, [rule])[0]
    except rule_simulation.SimulationError as exc:
        raise LearningError("; ".join(exc.details) or "invalid", reason="invalid") from exc
    data = rule_simulation.rule_data(parsed)
    data.pop("id", None)
    if not data["conditions"]:
        raise LearningError("A learned rule needs a condition.", reason="conditions")
    return data


def edit(row: LearnedSuggestion, candidate_text: str, *, by_user) -> LearnedSuggestion:
    """The person changes the candidate. The preview is dropped: a changed candidate needs a
    new one."""
    if row.status != LearnedSuggestion.Status.OPEN:
        raise LearningError("Only an open suggestion is edited.", reason="status")
    try:
        rule = json.loads(candidate_text or "")
    except json.JSONDecodeError as exc:
        raise LearningError(str(exc), reason="json") from exc
    row.candidate, row.simulation = _check_shape(rule, row), None
    row.save(update_fields=["candidate", "simulation", "updated_at"])
    _record("edited", row, by_user=by_user)
    return row


def _candidate_set(row: LearnedSuggestion) -> list[dict]:
    rules = rule_simulation.active_set(row.skill)
    return [*rules, row.candidate]


def preview(row: LearnedSuggestion, *, by_user) -> LearnedSuggestion:
    """The expected impact: the active rules against the active rules plus the candidate."""
    if row.status != LearnedSuggestion.Status.OPEN:
        raise LearningError("Only an open suggestion is previewed.", reason="status")
    try:
        simulation = rule_simulation.preview(
            row.skill,
            _candidate_set(row),
            days=thresholds(row.on_behalf_of).window_days,
            user=by_user,
        )
    except rule_simulation.SimulationError as exc:
        raise LearningError("; ".join(exc.details) or "invalid", reason="invalid") from exc
    row.simulation = simulation
    row.save(update_fields=["simulation", "updated_at"])
    return row


def preview_is_current(row: LearnedSuggestion) -> bool:
    """The preview was computed for exactly this candidate against the rules active now."""
    if row.simulation is None:
        return False
    return rule_simulation.is_fresh(row.simulation, json.dumps(_candidate_set(row)))


def constraints(row: LearnedSuggestion, *, now=None, conflicts_seen: bool = False) -> list[str]:
    """What stands against activating the candidate now; empty if nothing does. A preview that
    would have run a case automatically that the person edited or rejected blocks unless the
    person saw those exceptions and confirms (``conflicts_seen``)."""
    problems = []
    if row.status != LearnedSuggestion.Status.OPEN:
        problems.append("status")
    if row.skill not in PILOTS:
        problems.append("not_pilot")
    try:
        _check_shape(row.candidate, row)
    except LearningError as exc:
        problems.append(exc.reason)
    if not preview_is_current(row):
        problems.append("preview")
    elif (row.simulation.result.get("changes") or {}).get("conflicts") and not conflicts_seen:
        problems.append("conflicts")
    limits = thresholds(row.on_behalf_of)
    group = _groups(
        row.on_behalf_of, row.skill, row.field, now or timezone.now(), limits.window_days
    ).get((row.value, tuple(row.contexts or [])))
    if group is None or _evidence(group, limits) is None:
        problems.append("pattern")
    return problems


def accept(row: LearnedSuggestion, *, by_user, now=None, conflicts_seen: bool = False) -> Rule:
    """Write the rule, on the person's click, if every constraint holds now."""
    with transaction.atomic():
        row = LearnedSuggestion.objects.select_for_update().get(pk=row.pk)
        problems = constraints(row, now=now, conflicts_seen=conflicts_seen)
        if problems:
            raise LearningError(", ".join(problems), reason=problems[0])
        previous = rule_simulation.active_set(row.skill)
        data = row.candidate
        rule = Rule(
            name=data["name"],
            skill=row.skill,
            priority=data["priority"],
            enabled=True,
            conditions=data["conditions"],
            effect=data["effect"],
            note=f"Aus wiederholten Entscheidungen gelernt ({row.urn}).",
        )
        try:
            rule.full_clean()
        except ValidationError as exc:
            raise LearningError("; ".join(exc.messages), reason="invalid") from exc
        rule.save()
        row.status = LearnedSuggestion.Status.ACCEPTED
        row.rule_id_created, row.previous_rules = rule.pk, previous
        row.activated_at = row.decided_at = timezone.now()
        row.decided_by = by_user
        row.save()
        _record(
            "accepted",
            row,
            by_user=by_user,
            details={"rule": rule.pk, "category": data["effect"]["category"]},
        )
    return rule


def _mute(row: LearnedSuggestion, status: str, days: int, *, by_user) -> LearnedSuggestion:
    if days not in MUTE_DAYS:
        raise LearningError("Unknown period.", reason="days")
    if row.status not in (LearnedSuggestion.Status.OPEN, LearnedSuggestion.Status.MUTED):
        raise LearningError("Only an open suggestion is declined or muted.", reason="status")
    row.status = status
    row.muted_until = timezone.localdate() + timedelta(days=days)
    row.decided_at, row.decided_by = timezone.now(), by_user
    row.save()
    _record(status, row, by_user=by_user, details={"days": days})
    return row


def decline(row: LearnedSuggestion, *, days: int, by_user) -> LearnedSuggestion:
    return _mute(row, LearnedSuggestion.Status.DECLINED, days, by_user=by_user)


def mute(row: LearnedSuggestion, *, days: int, by_user) -> LearnedSuggestion:
    return _mute(row, LearnedSuggestion.Status.MUTED, days, by_user=by_user)


def revert(row: LearnedSuggestion, *, days: int = 90, by_user) -> LearnedSuggestion:
    """Disable the written rule; future runs are decided by the rules as they were. The rule
    row stays (disabled) as history, and the pattern is muted for ``days``."""
    with transaction.atomic():
        row = LearnedSuggestion.objects.select_for_update().get(pk=row.pk)
        if row.status != LearnedSuggestion.Status.ACCEPTED:
            raise LearningError("Only an accepted suggestion is reverted.", reason="status")
        rule = Rule.objects.filter(pk=row.rule_id_created).first()
        if rule is not None and rule.enabled:
            rule.enabled = False
            rule.save(update_fields=["enabled", "updated_at"])
        row.status = LearnedSuggestion.Status.REVERTED
        row.muted_until = timezone.localdate() + timedelta(days=days)
        row.decided_at, row.decided_by = timezone.now(), by_user
        row.save()
        _record("reverted", row, by_user=by_user, details={"rule": row.rule_id_created})
    return row


# --- after activation -------------------------------------------------------------------------


def monitor(row: LearnedSuggestion) -> dict | None:
    """Decisions on the pattern since the rule became active: automatic, failed, and cases a
    person still edited or rejected. Any failure or change is a regression."""
    if row.activated_at is None:
        return None
    decisions = Decision.objects.filter(
        on_behalf_of=row.on_behalf_of, skill=row.skill, proposed_at__gte=row.activated_at
    )
    runs = {
        str(run.urn): run
        for run in SkillRun.objects.filter(
            pk__in=[p for p in (_run_pk(d.run_urn) for d in decisions) if p]
        )
    }
    counts = {"automatic": 0, "failed": 0, "changed": 0, "total": 0}
    for decision in decisions:
        run = runs.get(decision.run_urn)
        if run is None or _value(run.result, row.field) != row.value:
            continue
        if sorted(run.contexts or []) != list(row.contexts or []):
            continue
        counts["total"] += 1
        counts["automatic"] += decision.outcome == Decision.Outcome.BY_RULE
        counts["failed"] += decision.execution == Decision.Execution.FAILED
        counts["changed"] += decision.outcome in (
            Decision.Outcome.EDITED,
            Decision.Outcome.REJECTED,
        )
    counts["regression"] = bool(counts["failed"] or counts["changed"])
    return counts


def regressions(user) -> list[LearnedSuggestion]:
    return [
        row
        for row in listing(user).filter(status=LearnedSuggestion.Status.ACCEPTED)
        if (monitor(row) or {}).get("regression")
    ]
