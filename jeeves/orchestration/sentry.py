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

"Als Support-Fall übernehmen" (ADR 0093): when the analysis stays hypothetical because the skill
has no code, the open proposal becomes a support case (``take_over``). Code writes the case's
request from the notice's data and the analysis; the proposal closes, so the issue comes from the
case only. With "… und Code recherchieren" the read-only code research (ADR 0057) starts once
the case is worked out, in the repository the support rules name for the product. If the
person ticks "In Sentry als gelöst markieren", the same click resolves the issue in Sentry: one
category C proposal with the action ``update_issue`` (short id from the run, status fixed by
code), approved by that click. A regression brings the error back as a new notice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from jeeves.agents import code_research
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import Connection, Tool
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.models import SkillRun

from . import support
from .models import Notice, SupportCase, Task
from .notices import REOPENED_KEY, SENTRY_SHORT_ID_RE, SENTRY_SKILL, dismiss
from .service import OfferError, submit

SKILL = SENTRY_SKILL
SOURCE = "sentry"


def analysis_of(notice: Notice) -> Task | None:
    """The task that analysed (or is analysing) this notice's Sentry issue, if any."""
    short_id = (notice.data or {}).get("short_id")
    if notice.source != SOURCE or not short_id:
        return None
    tasks = Task.objects.filter(kind=Task.Kind.SKILL, name=SKILL, inputs__sentry_issue=short_id)
    since = _reopened_at(notice)
    if since is not None:
        # The issue came back after a regression: earlier analyses belong to the old case.
        tasks = tasks.filter(created_at__gte=since)
    return (
        tasks.exclude(status__in=(Task.Status.FAILED, Task.Status.CANCELLED))
        .order_by("-created_at")
        .first()
    )


def _reopened_at(notice: Notice) -> datetime | None:
    value = (notice.data or {}).get(REOPENED_KEY)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_timezone.utc)


NO_ACTION_DISMISSAL = "orchestration.notice_dismissed_no_action"


def apply_no_action(task: Task, run: SkillRun) -> bool:
    """A verified "nothing to do" run closes the notice locally; returns whether it dismissed.

    One transaction under the notice's row lock: the notice is found by the task's notice URN
    (the person's own, Sentry), a notice that came back after the task started is left alone
    (a stale worker), and a delivery twice records one dismissal. Nothing is written to Sentry
    or Agira; the audit entry names Jeeves' skill, on behalf of the person.
    """
    result = run.result if isinstance(run.result, dict) else {}
    if result.get("disposition") != "no_action" or run.status != SkillRun.Status.OK:
        return False
    if run.proposal_urn:
        return False
    try:
        parsed = URN.parse(task.origin_urn)
    except InvalidURN:
        return False
    if (parsed.system, parsed.type) != ("jeeves", "notice") or not parsed.id.isdigit():
        return False
    with transaction.atomic():
        notice = (
            Notice.objects.select_for_update()
            .filter(pk=int(parsed.id), source=SOURCE, on_behalf_of=task.on_behalf_of)
            .first()
        )
        if notice is None or notice.resolved_at is not None:
            return False
        if (notice.data or {}).get("short_id") != (task.inputs or {}).get("sentry_issue"):
            return False
        reopened = _reopened_at(notice)
        if reopened is not None and reopened > task.created_at:
            return False
        if notice.dismissed_at is not None:
            return False
        notice.dismissed_at = timezone.now()
        notice.save(update_fields=["dismissed_at"])
        audit.record(
            action=NO_ACTION_DISMISSAL,
            on_behalf_of=task.on_behalf_of,
            object_urn=notice.urn,
            skill=SKILL,
            details={
                "source": SOURCE,
                "run": str(run.urn),
                "reason_code": str(result.get("reason_code", ""))[:50],
            },
        )
    return True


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


TAKEN_OVER_NOTE = "Als Support-Fall übernommen"
ANALYSIS_MAX = 8_000


def support_case_of(short_id: str) -> SupportCase | None:
    """The open support case taken over from this Sentry issue, if any."""
    if not short_id:
        return None
    return (
        SupportCase.objects.filter(sentry_issue=short_id, status__in=SupportCase.OPEN)
        .order_by("-created_at")
        .first()
    )


def can_take_over(proposal: Proposal) -> bool:
    return (
        bool(short_id_of(proposal))
        and proposal.status in Proposal.OPEN
        and bool(support.skill_name())
    )


def research_offered() -> bool:
    """Whether "… und Code recherchieren" is offered (the research needs its setup)."""
    return code_research.is_configured()


def request_text(proposal: Proposal) -> str:
    """The case's request, written by code: the Sentry data, then the analysis as hypothesis."""
    run = run_of(proposal)
    inputs = (run.inputs or {}) if run else {}
    result = run.result if run is not None and isinstance(run.result, dict) else {}
    short_id = short_id_of(proposal)
    lines = [f"Sentry-Fehler {short_id}: {inputs.get('title') or proposal.title}".strip()]
    for label, key in (
        ("Sentry-Projekt", "sentry_project"),
        ("Stelle laut Sentry", "sentry_culprit"),
        ("Link", "sentry_url"),
    ):
        if isinstance(inputs.get(key), str) and inputs[key]:
            lines.append(f"{label}: {inputs[key]}")
    title = result.get("title") if isinstance(result.get("title"), str) else ""
    description = result.get("description") if isinstance(result.get("description"), str) else ""
    if title or description:
        lines += [
            "",
            "Erste Analyse aus Sentry (ohne Quellcode, Hypothesen, im Code zu prüfen):",
            "",
        ]
        if title:
            lines.append(f"### {title.strip()}")
        if description:
            lines.append(description.strip()[:ANALYSIS_MAX])
    return "\n".join(lines)[: support.REQUEST_MAX]


RESOLVE_SKILL = "sentry-resolve"
RESOLVE_TOOL = "update_issue"
RESOLVED = "resolved"


@dataclass(frozen=True)
class TakeOver:
    case: SupportCase
    # The proposal that resolves the issue in Sentry, if the person asked for it.
    resolution: Proposal | None = None

    @property
    def resolved(self) -> bool:
        return self.resolution is not None and self.resolution.status == Proposal.Status.EXECUTED


def _resolve_tool() -> Tool | None:
    """Sentry's ``update_issue``, classified *write*, with the arguments code fills."""
    tool = Tool.objects.filter(
        connection__slug=SOURCE, name=RESOLVE_TOOL, classification=Tool.Classification.WRITE
    ).first()
    properties = (tool.input_schema or {}).get("properties") or {} if tool else {}
    if tool is None or not {"issueId", "status"} <= set(properties):
        return None
    return tool


def resolve_offered() -> bool:
    """Whether "In Sentry als gelöst markieren" is offered with the take-over."""
    return _resolve_tool() is not None


def resolve_action(short_id: str) -> dict | None:
    """The one declared action that resolves a Sentry issue. Every argument comes from code."""
    tool = _resolve_tool()
    if tool is None or not SENTRY_SHORT_ID_RE.match(short_id or ""):
        return None
    arguments = {"issueId": short_id, "status": RESOLVED}
    connection = Connection.objects.filter(slug=SOURCE).first()
    organization = (connection.config or {}).get("organization") if connection else None
    properties = (tool.input_schema or {}).get("properties") or {}
    if "organizationSlug" in properties and isinstance(organization, str) and organization:
        arguments["organizationSlug"] = organization
    return {
        "name": "resolve_sentry_issue",
        "connection": SOURCE,
        "tool": RESOLVE_TOOL,
        "arguments": arguments,
        "target_args": sorted(set(tool.target_args or []) & set(arguments)),
    }


def resolve_in_sentry(short_id: str, case: SupportCase, *, by_user) -> Proposal:
    """Resolve the Sentry issue, approved by the person's take-over click (category C).

    If the write is refused (tool gate, daily limit), the proposal stays visible with its
    execution status; nothing is retried.
    """
    action = resolve_action(short_id)
    if action is None:
        raise OfferError(
            "Sentry update_issue ist nicht als schreibend eingestuft.", reason="unknown_tool"
        )
    proposal = approvals.create(
        skill=RESOLVE_SKILL,
        run_urn=str(case.urn),
        category="C",
        title=f"In Sentry als gelöst markieren: {short_id}",
        actions=[action],
        on_behalf_of=by_user,
        summary=f"Als Support-Fall übernommen ({case.urn}). Tritt der Fehler erneut auf, "
        "meldet Sentry ihn als Regression und er kommt als neuer Hinweis zurück.",
    )
    try:
        return approvals.approve(
            proposal,
            by_user=by_user,
            expected_fingerprint=proposal.fingerprint,
            note="Mit der Übernahme als Support-Fall freigegeben.",
        )
    except approvals.ProposalError:
        proposal.refresh_from_db()
        return proposal


def take_over(
    proposal: Proposal, *, by_user, research: bool = False, resolve: bool = False
) -> TakeOver:
    """Take a Sentry proposal over as a support case (ADR 0093).

    Returns the open case of the same Sentry issue if there already is one. The proposal closes
    with a note naming the case, so the Agira issue comes from the case only. With ``resolve``
    the issue is resolved in Sentry afterwards (``resolve_in_sentry``).
    """
    short_id = short_id_of(proposal)
    if not short_id:
        raise OfferError("Kein Vorschlag zu einem Sentry-Fehler.", reason="not_sentry")
    if proposal.status not in Proposal.OPEN:
        raise OfferError("Der Vorschlag ist schon entschieden.", reason="decided")
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if proposal.status not in Proposal.OPEN:
            raise OfferError("Der Vorschlag ist schon entschieden.", reason="decided")
        case = support_case_of(short_id)
        if case is None:
            run = run_of(proposal)
            result = run.result if run is not None and isinstance(run.result, dict) else {}
            product = result.get("product") if isinstance(result.get("product"), str) else ""
            case = support.create(
                request_text(proposal),
                by_user=by_user,
                product=product,
                origin=SupportCase.Origin.SENTRY,
                sentry_issue=short_id,
                research_on_ready=research,
            )
        approvals.reject(proposal, by_user=by_user, note=f"{TAKEN_OVER_NOTE}: {case.urn}")
    resolution = resolve_in_sentry(short_id, case, by_user=by_user) if resolve else None
    return TakeOver(case=case, resolution=resolution)
