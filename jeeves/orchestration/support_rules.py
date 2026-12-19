"""Support rules maintained in the app (ADR 0086).

A support rule is an ordinary ``Rule`` (ADR 0023) of the skill ``support-case`` in one fixed
shape: one condition ``result.product eq <product>`` and an effect with targets only
(``agira_project``, ``agira_type``, ``github_repo``, optionally ``github_ref``, and
``issue_target: github`` when the issue goes to GitHub instead of Agira, ADR 0106). The rules engine
reads it like every other rule; this module only writes that shape, so nothing about how targets
are decided changes.

- **Picked, not typed:** the Agira project comes from Agira's ``list_projects`` and the issue
  type from ``list_item_types`` (both *read* tools of the connection ``agira``). A pick is
  checked against the list before it is saved; a number that is not in it is refused. If the
  type list is not available (tool missing or not classified), a positive number is accepted so
  that a missing tool does not block the page.
- **Repository:** typed as ``owner/repo`` or left empty. Empty takes the repository Agira names
  on the chosen project, decided by code when the rule is saved; the stored rule always holds
  the value it acts on.
- **Issue target:** Agira (default) needs project and type; GitHub needs the repository, which
  is then both the code research's and the issue's target. Agira's fields are optional then.
- **One rule per product** (case-insensitive), so it is clear which rule a case follows.
- Rules in any other shape (more conditions, a category, ``*``) are shown but left to the
  admin; this page never rewrites a rule it did not write.
- Every change is audited with metadata only. There is no MCP tool for it: rules change only by
  a person in the app (ADR 0033).
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction

from jeeves.agents import code_research
from jeeves.audit import service as audit
from jeeves.rules.models import Rule
from jeeves.skills.sources import agira_item_type_list, agira_project_list

from . import support

PRODUCT_FIELD = "result.product"
TARGET_KEYS = ("agira_project", "agira_type", "github_repo", "github_ref", "issue_target")
PRODUCT_MAX = 100
NAME_PREFIX = "Support: "


class SupportRuleError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class SupportRule:
    rule: Rule
    managed: bool
    product: str = ""
    agira_project: int | None = None
    agira_type: int | None = None
    github_repo: str = ""
    github_ref: str = ""
    issue_target: str = support.AGIRA

    @property
    def pk(self) -> int:
        return self.rule.pk

    @property
    def enabled(self) -> bool:
        return self.rule.enabled


def _positive_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def parse(rule: Rule) -> SupportRule:
    """The rule as this page understands it; ``managed`` only for the fixed shape."""
    conditions, effect = rule.conditions or [], rule.effect or {}
    product = ""
    shape = (
        rule.skill == support.skill_name()
        and len(conditions) == 1
        and isinstance(conditions[0], dict)
        and set(conditions[0]) == {"field", "op", "value"}
        and conditions[0].get("field") == PRODUCT_FIELD
        and conditions[0].get("op") == "eq"
        and isinstance(conditions[0].get("value"), str)
        and set(effect) <= {"targets"}
        and isinstance(effect.get("targets", {}), dict)
        and set(effect.get("targets", {})) <= set(TARGET_KEYS)
        and effect.get("targets", {}).get("issue_target", support.AGIRA) in support.ISSUE_TARGETS
    )
    if shape:
        product = conditions[0]["value"]
    targets = effect.get("targets") if isinstance(effect.get("targets"), dict) else {}
    repo, ref = targets.get("github_repo"), targets.get("github_ref")
    return SupportRule(
        rule=rule,
        managed=bool(shape and product.strip()),
        product=product,
        agira_project=_positive_int(targets.get("agira_project")),
        agira_type=_positive_int(targets.get("agira_type")),
        github_repo=repo if isinstance(repo, str) else "",
        github_ref=ref if isinstance(ref, str) else "",
        issue_target=support.issue_target(targets),
    )


def rules() -> list[SupportRule]:
    """All rules of the support skill, in the order the engine reads them."""
    return [
        parse(rule)
        for rule in Rule.objects.filter(skill=support.skill_name()).order_by("priority", "id")
    ]


def get(pk: int) -> SupportRule | None:
    rule = Rule.objects.filter(pk=pk, skill=support.skill_name()).first()
    return parse(rule) if rule else None


def for_product(product: str) -> SupportRule | None:
    """The managed rule for ``product`` (case-insensitive), if there is one."""
    wanted = (product or "").strip().casefold()
    if not wanted:
        return None
    for item in rules():
        if item.managed and item.product.strip().casefold() == wanted:
            return item
    return None


def choices(by_user) -> dict:
    """Agira's projects and item types for the form, each a list or a reason why not."""
    return {
        "projects": agira_project_list(by_user),
        "types": agira_item_type_list(by_user),
    }


def _check(
    *,
    product: str,
    agira_project,
    agira_type,
    github_repo: str,
    github_ref: str,
    lists: dict,
    exclude: int | None,
    issue_target: str = support.AGIRA,
) -> dict:
    product = " ".join((product or "").split())
    if not product or len(product) > PRODUCT_MAX:
        raise SupportRuleError("Product missing or too long.", reason="product")
    other = for_product(product)
    if other is not None and other.pk != exclude:
        raise SupportRuleError("A rule for this product exists.", reason="duplicate")

    if issue_target not in support.ISSUE_TARGETS:
        raise SupportRuleError("Unknown issue target.", reason="issue_target")
    github = issue_target == support.GITHUB
    project_id, type_id, project = _positive_int(agira_project), _positive_int(agira_type), None
    if not github or project_id is not None or type_id is not None:
        # Agira is the target, or the person picked Agira values anyway: check them.
        projects = lists.get("projects")
        if isinstance(projects, str):
            raise SupportRuleError(f"Agira projects {projects}.", reason="agira_unavailable")
        project = next((p for p in projects if p["id"] == project_id), None)
        if project is None:
            raise SupportRuleError("Unknown Agira project.", reason="agira_project")
        types = lists.get("types")
        if type_id is None or (
            isinstance(types, list) and not any(t["id"] == type_id for t in types)
        ):
            raise SupportRuleError("Unknown Agira item type.", reason="agira_type")

    repo = (github_repo or "").strip() or (project or {}).get("github_repo") or ""
    if (repo or github) and not code_research.valid_repo(repo):
        raise SupportRuleError("Invalid repository.", reason="github_repo")
    ref = (github_ref or "").strip()
    if not code_research.valid_ref(ref):
        raise SupportRuleError("Invalid branch.", reason="github_ref")

    targets = {}
    if project_id is not None:
        targets.update(agira_project=project_id, agira_type=type_id)
    if github:
        targets["issue_target"] = support.GITHUB
    if repo:
        targets["github_repo"] = repo
    if ref:
        targets["github_ref"] = ref
    return {"product": product, "targets": targets}


def save(
    *,
    by_user,
    product: str,
    agira_project,
    agira_type,
    github_repo: str = "",
    github_ref: str = "",
    issue_target: str = support.AGIRA,
    enabled: bool = True,
    rule: SupportRule | None = None,
    lists: dict | None = None,
) -> SupportRule:
    """Create or change a support rule. ``lists`` are the choices the person saw; without them
    they are read again."""
    if rule is not None and not rule.managed:
        raise SupportRuleError("Rule is maintained in the admin.", reason="not_managed")
    checked = _check(
        product=product,
        agira_project=agira_project,
        agira_type=agira_type,
        github_repo=github_repo,
        github_ref=github_ref,
        lists=lists if lists is not None else choices(by_user),
        exclude=rule.pk if rule else None,
        issue_target=issue_target or support.AGIRA,
    )
    with transaction.atomic():
        stored = rule.rule if rule else Rule(skill=support.skill_name())
        created = stored.pk is None
        stored.name = f"{NAME_PREFIX}{checked['product']}"[:200]
        stored.conditions = [{"field": PRODUCT_FIELD, "op": "eq", "value": checked["product"]}]
        stored.effect = {"targets": checked["targets"]}
        stored.enabled = bool(enabled)
        stored.save()
        audit.record(
            action=(
                "orchestration.support_rule_created"
                if created
                else "orchestration.support_rule_changed"
            ),
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=f"jeeves:rule:{stored.pk}",
            skill=support.skill_name(),
            details={"targets": sorted(checked["targets"]), "enabled": stored.enabled},
        )
    return parse(stored)


def set_enabled(rule: SupportRule, enabled: bool, *, by_user) -> SupportRule:
    if not rule.managed:
        raise SupportRuleError("Rule is maintained in the admin.", reason="not_managed")
    if rule.rule.enabled != bool(enabled):
        rule.rule.enabled = bool(enabled)
        rule.rule.save(update_fields=["enabled", "updated_at"])
        audit.record(
            action=(
                "orchestration.support_rule_enabled"
                if enabled
                else "orchestration.support_rule_disabled"
            ),
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=f"jeeves:rule:{rule.pk}",
            skill=support.skill_name(),
        )
    return parse(rule.rule)


def delete(rule: SupportRule, *, by_user) -> None:
    if not rule.managed:
        raise SupportRuleError("Rule is maintained in the admin.", reason="not_managed")
    pk = rule.pk
    with transaction.atomic():
        rule.rule.delete()
        audit.record(
            action="orchestration.support_rule_deleted",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=f"jeeves:rule:{pk}",
            skill=support.skill_name(),
        )


def labels(items: list[SupportRule], lists: dict) -> list[dict]:
    """Rows for the page: names from the lists the page already loaded, numbers otherwise."""
    projects = {p["id"]: p["name"] for p in lists.get("projects") or [] if isinstance(p, dict)}
    types = {t["id"]: t["name"] for t in lists.get("types") or [] if isinstance(t, dict)}
    return [
        {
            "item": item,
            "project": projects.get(item.agira_project, ""),
            "type": types.get(item.agira_type, ""),
        }
        for item in items
    ]
