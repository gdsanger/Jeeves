"""Pick up a Sentry error: analyse it and propose an Agira issue (ADR 0040).

A Sentry notice (``jeeves.orchestration.notices``, watch ``sentry``) only points to an error.
When the person clicks "Analysieren" on it, this module starts one task for the skill
``sentry-to-agira``. Its inputs are built by code from the notice (short id, project, link),
never by a model. The skill reads the issue's details, related context and open Agira items,
and proposes one Agira issue; the Agira project comes from rules (``input.sentry_project``).

"Verwerfen: nichts zu tun" (ADR 0041) closes the proposal and dismisses the Sentry notice of that
short id, or dismisses a notice directly before any analysis. Nothing is written to Sentry; the
notice comes back only if Sentry resolves the issue and it later returns (a regression).

One analysis per Sentry issue: while a task for the same short id is open or finished, a second
click starts nothing. Only a failed or cancelled run may be started again. Nothing here runs
without the click, so an error storm in Sentry costs no tokens.
"""

from __future__ import annotations

import logging

from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.rules.models import Rule
from jeeves.skills.definition import SkillInvalid
from jeeves.skills.models import SkillRun
from jeeves.skills.runner import ActionResolutionError, resolve_with_targets

from .models import Notice, Task
from .notices import SENTRY_SHORT_ID_RE, SENTRY_SKILL, dismiss, entries
from .service import OfferError, submit

logger = logging.getLogger(__name__)

SKILL = SENTRY_SKILL
SOURCE = "sentry"


def analysis_of(notice: Notice) -> Task | None:
    """The task that analysed (or is analysing) this notice's Sentry issue, if any."""
    short_id = (notice.data or {}).get("short_id")
    if notice.source != SOURCE or not short_id:
        return None
    return (
        Task.objects.filter(kind=Task.Kind.SKILL, name=SKILL, inputs__sentry_issue=short_id)
        .exclude(status__in=(Task.Status.FAILED, Task.Status.CANCELLED))
        .order_by("-created_at")
        .first()
    )


def inputs_for(notice: Notice) -> dict:
    data = notice.data or {}
    short_id = data.get("short_id")
    if notice.source != SOURCE or not isinstance(short_id, str):
        raise OfferError("Kein Sentry-Hinweis.", reason="not_sentry")
    if not SENTRY_SHORT_ID_RE.match(short_id):
        raise OfferError("Sentry-Kennung unlesbar.", reason="invalid_short_id")
    inputs = {"sentry_issue": short_id, "title": notice.title[:300]}
    if isinstance(data.get("project"), str) and data["project"]:
        inputs["sentry_project"] = data["project"][:100]
    if isinstance(data.get("culprit"), str) and data["culprit"]:
        inputs["sentry_culprit"] = data["culprit"][:200]
    if isinstance(data.get("url"), str) and data["url"].startswith("https://"):
        inputs["sentry_url"] = data["url"][:500]
    return inputs


def analyse(notice: Notice, *, by_user) -> Task:
    """Start the analysis of a Sentry notice once. Raises ``OfferError`` if it cannot start."""
    if notice.resolved_at is not None:
        raise OfferError("Der Hinweis ist schon erledigt.", reason="resolved")
    inputs = inputs_for(notice)
    with transaction.atomic():
        # Lock the notice so two quick clicks cannot start two analyses.
        Notice.objects.select_for_update().get(pk=notice.pk)
        if analysis_of(notice) is not None:
            raise OfferError("Dieser Fehler wird schon analysiert.", reason="already_analysed")
        return submit(
            Task.Kind.SKILL,
            SKILL,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(notice.urn),
        )


DISCARD_NOTE = "Verworfen: nichts zu tun."


def run_of(proposal: Proposal) -> SkillRun | None:
    if proposal.skill != SKILL or not proposal.run_urn.startswith("jeeves:run:"):
        return None
    run_id = proposal.run_urn.rsplit(":", 1)[-1]
    return SkillRun.objects.filter(pk=run_id).first() if run_id.isdigit() else None


def short_id_of(proposal: Proposal) -> str:
    """The Sentry short id a ``sentry-to-agira`` proposal is about (from its run's inputs)."""
    run = run_of(proposal)
    value = (run.inputs or {}).get("sentry_issue") if run else None
    return value if isinstance(value, str) else ""


def discard(proposal: Proposal, *, by_user, note: str = "") -> Proposal:
    """Nothing to do: close the proposal and dismiss the notice of its Sentry issue."""
    short_id = short_id_of(proposal)
    if not short_id:
        raise OfferError("Kein Vorschlag zu einem Sentry-Fehler.", reason="not_sentry")
    text = f"{DISCARD_NOTE} {note}".strip()
    proposal = approvals.reject(proposal, by_user=by_user, note=text[:2000])
    notice = Notice.objects.filter(source=SOURCE, key=short_id).first()
    if notice is not None:
        dismiss(notice, by_user=by_user)
    return proposal


def discard_notice(notice: Notice, *, by_user) -> Notice:
    """Nothing to do, decided right on the notice, without an analysis."""
    if notice.source != SOURCE:
        raise OfferError("Kein Sentry-Hinweis.", reason="not_sentry")
    return dismiss(notice, by_user=by_user)


def notice_of(proposal: Proposal) -> Notice | None:
    """The Sentry notice a ``sentry-to-agira`` proposal is about, open or resolved."""
    short_id = short_id_of(proposal)
    return Notice.objects.filter(source=SOURCE, key=short_id).first() if short_id else None


def reanalyse(proposal: Proposal, *, by_user) -> Task:
    """Analyse again, e.g. after a missing rule was added: close the open proposal and start a
    new run for the same Sentry issue. Only while Sentry still lists the issue."""
    notice = notice_of(proposal)
    if notice is None or proposal.status not in Proposal.OPEN:
        raise OfferError("Dieser Vorschlag lässt sich nicht neu analysieren.", reason="not_offered")
    if notice.resolved_at is not None:
        raise OfferError("Der Fehler ist in Sentry schon gelöst.", reason="resolved")
    inputs = inputs_for(notice)
    with transaction.atomic():
        Notice.objects.select_for_update().get(pk=notice.pk)
        if Task.objects.filter(
            kind=Task.Kind.SKILL,
            name=SKILL,
            inputs__sentry_issue=notice.key,
            status__in=Task.OPEN,
        ).exists():
            raise OfferError("Dieser Fehler wird schon analysiert.", reason="already_analysed")
        approvals.reject(proposal, by_user=by_user, note="Neu analysiert.")
        return submit(
            Task.Kind.SKILL,
            SKILL,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(notice.urn),
        )


# --- Choosing the Agira target in the app (ADR 0042) -------------------------------------

AGIRA_CONNECTION = "agira"
AGIRA_PROJECTS_TOOL = "list_projects"
TARGET_KEYS = ("agira_project", "agira_type")


def needs_target(proposal: Proposal) -> SkillRun | None:
    """The run, if this open Sentry proposal only lacks its Agira target (no rule matched)."""
    if proposal.status not in Proposal.OPEN or proposal.actions:
        return None
    run = run_of(proposal)
    if run is None or run.error_type != "missing_rule_target" or not isinstance(run.result, dict):
        return None
    return run


def agira_projects(*, on_behalf_of) -> list[dict]:
    """Agira's projects (id, name) for the choice, if ``list_projects`` is classified read."""
    connection = Connection.objects.filter(slug=AGIRA_CONNECTION, enabled=True).first()
    tool = (
        Tool.objects.filter(connection=connection, name=AGIRA_PROJECTS_TOOL).first()
        if connection
        else None
    )
    if tool is None or not tool.is_callable or tool.classification != Tool.Classification.READ:
        return []
    try:
        result = call_tool(connection, AGIRA_PROJECTS_TOOL, {}, on_behalf_of=on_behalf_of)
    except (McpError, ToolRefused) as exc:
        logger.warning("Agira project list failed: %s", type(exc).__name__)
        return []
    if result.is_error:
        return []
    projects = [
        {"id": p["id"], "name": " ".join(str(p.get("name") or p["id"]).split())[:100]}
        for p in entries(result)
        if isinstance(p, dict) and isinstance(p.get("id"), int) and not isinstance(p["id"], bool)
    ]
    return sorted(projects, key=lambda p: p["name"].lower())


def default_type() -> int | None:
    """The Agira item type of an existing rule for this skill, as a suggestion."""
    for rule in Rule.objects.filter(enabled=True, skill=SKILL).order_by("priority", "id"):
        value = (rule.effect.get("targets") or {}).get("agira_type")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _positive(value) -> int:
    try:
        number = int(str(value).strip())
    except ValueError as exc:
        raise OfferError(
            "Bitte Projekt und Typ als Zahl angeben.", reason="invalid_target"
        ) from exc
    if number <= 0:
        raise OfferError("Bitte Projekt und Typ als Zahl angeben.", reason="invalid_target")
    return number


def choose_target(
    proposal: Proposal, *, project_id, type_id, remember: bool, by_user, projects=None
) -> Proposal:
    """The person picks the Agira project and type for a proposal no rule could target.

    Creates a new pending proposal with the resolved action (category C: the person approves
    it as usual) and closes the old one. The targets come from the person's choice, never from
    the model. With ``remember``, a rule for the Sentry project is stored as well, so the next
    error of that project gets its target from rules.
    """
    run = needs_target(proposal)
    if run is None:
        raise OfferError("Dieser Vorschlag braucht kein Ziel.", reason="not_offered")
    targets = {"agira_project": _positive(project_id), "agira_type": _positive(type_id)}
    if projects and targets["agira_project"] not in {p["id"] for p in projects}:
        raise OfferError("Dieses Agira-Projekt gibt es nicht.", reason="invalid_target")
    try:
        actions = resolve_with_targets(run, targets)
    except (ActionResolutionError, SkillInvalid) as exc:
        raise OfferError(
            f"Die Aktion lässt sich nicht auflösen: {exc}", reason="unresolved"
        ) from exc
    sentry_project = (run.inputs or {}).get("sentry_project")
    with transaction.atomic():
        approvals.reject(
            proposal,
            by_user=by_user,
            note=f"Ziel gewählt: Agira-Projekt {targets['agira_project']}.",
        )
        new = approvals.create(
            skill=SKILL,
            run_urn=str(run.urn),
            category="C",
            title=proposal.title,
            actions=actions,
            on_behalf_of=by_user,
            summary=run.reasoning or "",
            contexts=proposal.contexts,
        )
        if remember and isinstance(sentry_project, str) and sentry_project:
            rule = Rule.objects.create(
                name=f"Sentry {sentry_project} → Agira-Projekt {targets['agira_project']}"[:200],
                skill=SKILL,
                conditions=[{"field": "input.sentry_project", "op": "eq", "value": sentry_project}],
                effect={"targets": targets},
                note="Am Vorschlag gewählt.",
            )
            audit.record(
                action="rules.rule_created",
                actor_user=by_user,
                on_behalf_of=by_user,
                object_urn=f"jeeves:rule:{rule.pk}",
                skill=SKILL,
            )
    return new
