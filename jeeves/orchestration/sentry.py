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

from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.skills.models import SkillRun

from .models import Notice, Task
from .notices import SENTRY_SHORT_ID_RE, SENTRY_SKILL, dismiss
from .service import OfferError, submit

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


def missing_rule_project(proposal: Proposal) -> str:
    """The Sentry project of an open proposal that failed only for lack of a rule, else "".

    Targets come from rules by design (ADR 0040): the proposal page then points to creating
    the rule instead of offering a target choice (ADR 0041).
    """
    if proposal.status not in Proposal.OPEN or proposal.actions:
        return ""
    run = run_of(proposal)
    if run is None or run.error_type != "missing_rule_target":
        return ""
    value = (run.inputs or {}).get("sentry_project")
    return value if isinstance(value, str) else ""
