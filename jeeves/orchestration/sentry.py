"""Pick up a Sentry error: analyse it and propose an Agira issue (ADR 0040).

A Sentry notice (``jeeves.orchestration.notices``, watch ``sentry``) only points to an error.
When the person clicks "Analysieren" on it, this module starts one task for the skill
``sentry-to-agira``. Its inputs are built by code from the notice (short id, project, link),
never by a model. The skill reads the issue's details, related context and open Agira items,
and proposes one Agira issue; the Agira project comes from rules (``input.sentry_project``).

One analysis per Sentry issue: while a task for the same short id is open or finished, a second
click starts nothing. Only a failed or cancelled run may be started again. Nothing here runs
without the click, so an error storm in Sentry costs no tokens.
"""

from __future__ import annotations

from django.db import transaction

from .models import Notice, Task
from .notices import SENTRY_SHORT_ID_RE
from .service import OfferError, submit

SKILL = "sentry-to-agira"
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
