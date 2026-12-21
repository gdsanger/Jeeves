"""A proposal that only lacks a rule target (ADR 0139).

Targets come from rules, never from a model (ADR 0023). A skill that did its work but finds no
rule for a target (``mail-to-agira-issue`` for a product no rule knows, ``sentry-to-agira`` for
a new Sentry project) ends without actions. That is no unclear case: the result is there, the
person's rule is missing. So such a proposal

- is never folded into an agent's proposal (``jeeves.agents.runner``), it stays under
  "Braucht dich" on its own;
- shows the card "Regel fehlt" with a link to the rule form, prefilled by code: the skill, one
  condition (the Sentry project, or the product the result names) and every rule target the
  skill's actions need, set to 0 for the person to fill in;
- offers "Neu analysieren": the same skill runs again with the same inputs once the rule
  exists. An open proposal closes as "Erledigt"; one folded before this rule existed stays
  folded and can be analysed again once, so it can still be saved.

Nothing here writes a rule: the person saves it in the admin.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.skills.definition import SkillInvalid
from jeeves.skills.definition import load as load_skill
from jeeves.skills.runner import missing_rule_run

from .models import Task
from .service import OfferError, submit

# The fact a rule for the skill is usually keyed on, in the order they win.
CONDITION_FIELDS = (("input", "sentry_project"), ("result", "product"))
NOTE = "Neu analysiert (Regel fehlte)"


@dataclass(frozen=True)
class MissingRule:
    skill: str
    targets: list[str] = field(default_factory=list)
    condition_field: str = ""
    condition_value: str = ""


def _rule_paths(skill) -> list[str]:
    paths: list[str] = []
    for spec in skill.actions:
        if spec.connection_by == "repo_owner" and spec.connection_from:
            paths.append(spec.connection_from)
        paths += [s.path for s in spec.arguments.values() if s.source == "rule"]
    return list(dict.fromkeys(paths))


def of(proposal: Proposal) -> MissingRule | None:
    """What the rule for this proposal needs, or ``None`` if the proposal is not such a case."""
    run = missing_rule_run(proposal)
    if run is None:
        return None
    try:
        skill = load_skill(run.skill)
    except SkillInvalid:
        return None
    facts = {"input": run.inputs or {}, "result": run.result or {}}
    condition_field = condition_value = ""
    for root, key in CONDITION_FIELDS:
        value = facts[root].get(key) if isinstance(facts[root], dict) else None
        if isinstance(value, str) and value.strip():
            condition_field, condition_value = f"{root}.{key}", value.strip()
            break
    return MissingRule(
        skill=run.skill,
        targets=_rule_paths(skill),
        condition_field=condition_field,
        condition_value=condition_value,
    )


def rule_name(missing: MissingRule) -> str:
    return (
        f"{missing.skill}: {missing.condition_value}"
        if missing.condition_value
        else (missing.skill)
    )


def _task(proposal: Proposal, skill: str) -> Task | None:
    """The latest run of the skill started from this proposal by "Neu analysieren"."""
    return (
        Task.objects.filter(kind=Task.Kind.SKILL, name=skill, origin_urn=str(proposal.urn))
        .order_by("-created_at")
        .first()
    )


def reanalyse_offered(proposal: Proposal) -> bool:
    """Open: always (the click closes it). Folded: once, the new run carries the case."""
    missing = of(proposal)
    if missing is None:
        return False
    task = _task(proposal, missing.skill)
    if proposal.status in Proposal.OPEN:
        return task is None or task.status not in Task.OPEN
    return task is None


def reanalyse(proposal: Proposal, *, by_user) -> Task:
    """Run the proposal's skill again with the inputs it had, e.g. after the rule was added."""
    if not reanalyse_offered(proposal):
        raise OfferError("Das lässt sich hier nicht neu analysieren.", reason="not_offered")
    run = missing_rule_run(proposal)
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if not reanalyse_offered(proposal):
            raise OfferError("Das läuft schon.", reason="already_running")
        task = submit(
            Task.Kind.SKILL,
            run.skill,
            dict(run.inputs or {}),
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(proposal.urn),
            contexts=list(proposal.contexts or []),
        )
        if proposal.status in Proposal.OPEN:
            approvals.reject(proposal, by_user=by_user, note=f"{NOTE} ({task.urn})")
    audit.record(
        action="orchestration.missing_rule_reanalysed",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=proposal.urn,
        skill=run.skill,
        details={"task": str(task.urn)},
    )
    return task
