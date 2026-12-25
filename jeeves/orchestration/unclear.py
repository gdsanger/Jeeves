"""Ways forward from an unclear proposal (ADR 0075).

An unclear proposal has no actions; ADR 0051 gave it two closings, "Erledigt" and
"Verwerfen". That leaves the person alone with the case when Jeeves was close but not sure.
Here code offers the next steps, all built from what the proposal is about (its *subject*:
the mail, file, todo or other source the run read), never from model output:

- **Aufgabe anlegen**: the person's text (prefilled by code from title, summary and the run's
  reasoning) becomes a todo (``todos.capture``); the proposal closes as "Erledigt" with the
  todo named in the note.
- **Erneut versuchen**: the same skill or agent runs again with the inputs it had, plus the
  person's optional hint, if the skill or agent declares one (``hint`` or ``instruction`` in
  its input schema). Its new proposal goes through approval as usual; the unclear one closes
  as "Erledigt". One open run per skill and trigger at a time.
- Everything else reuses what already exists and is only shown here: "Stattdessen"
  (``reclassify``, ADR 0060) for mails, "Stattdessen" for uploads (ADR 0052), the matter panel
  (ADR 0065), the support case (ADR 0057), the source page with its actions and skill
  suggestions (ADR 0056, ADR 0067) and the capability check with the proposal as its source
  (ADR 0129, ADR 0136), the way to an improvement. Those that only add or look leave the
  proposal open.

Nothing here runs without a person's click; a Sentry proposal keeps its own "Neu analysieren"
(ADR 0040) and a support proposal goes back to its case.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.db import transaction

from jeeves.agents.definition import AgentInvalid
from jeeves.agents.definition import load as load_agent
from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.context.models import Source
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.definition import SkillInvalid
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun

from . import reclassify, sentry, todos
from .models import Task, Todo
from .service import OfferError, submit

HINT_MAX = 1000
HINT_KEYS = ("hint", "instruction")
TEXT_PART = 600
# Inputs that point at what a run read, in the order they win.
SUBJECT_KEYS = ("mail_urn", "upload_urn", "attachment_urn", "todo_urn", "source_urn")


@dataclass(frozen=True)
class Subject:
    """What the proposal is about: a URN and, if it is in the context, its source."""

    urn: str
    kind: str
    title: str
    source: Source | None


def _run_pk(proposal: Proposal, prefix: str) -> int | None:
    if not proposal.run_urn.startswith(prefix):
        return None
    value = proposal.run_urn.removeprefix(prefix)
    return int(value) if value.isdigit() else None


def skill_run(proposal: Proposal) -> SkillRun | None:
    pk = _run_pk(proposal, "jeeves:run:")
    return SkillRun.objects.filter(pk=pk).first() if pk is not None else None


def agent_run(proposal: Proposal) -> AgentRun | None:
    pk = _run_pk(proposal, "jeeves:agentrun:")
    return AgentRun.objects.filter(pk=pk).first() if pk is not None else None


def is_open(proposal: Proposal) -> bool:
    return proposal.status == Proposal.Status.UNCLEAR


def _subject_urn(proposal: Proposal) -> str:
    mail = reclassify.mail_of(proposal)
    if mail is not None:
        return str(mail.urn)
    run = skill_run(proposal) or agent_run(proposal)
    inputs = (run.inputs if run is not None else None) or {}
    for key in SUBJECT_KEYS:
        value = inputs.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            URN.parse(value)
        except InvalidURN:
            continue
        return value
    return ""


def subject_of(proposal: Proposal) -> Subject | None:
    """The mail, file, todo or source the proposal's run read; ``None`` if there is none."""
    urn = _subject_urn(proposal)
    if not urn:
        return None
    source = Source.objects.filter(urn=urn).first()
    kind = source.kind if source is not None else URN.parse(urn).type
    return Subject(urn=urn, kind=kind, title=source.title if source else "", source=source)


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def todo_text(proposal: Proposal) -> str:
    """The todo code suggests; the person edits it before capturing."""
    run = skill_run(proposal)
    reasoning = run.reasoning if run is not None else ""
    lines = [_text(proposal.title, 300) or "Unklaren Vorschlag klären"]
    summary = _text(proposal.summary, TEXT_PART)
    if summary and summary != lines[0]:
        lines += ["", summary]
    reasoning = _text(reasoning, TEXT_PART)
    if reasoning and reasoning not in (summary, lines[0]):
        lines += ["", f"Jeeves war unsicher: {reasoning}"]
    subject = subject_of(proposal)
    if subject is not None:
        lines += ["", f"Quelle: {subject.title or subject.urn} ({subject.urn})"]
    return "\n".join(lines)


def to_todo(proposal: Proposal, text: str, *, by_user) -> Todo:
    """Capture the person's text as a todo and close the unclear proposal as "Erledigt"."""
    if not is_open(proposal):
        raise approvals.ProposalError("Proposal is not unclear.", reason="not_unclear")
    with transaction.atomic():
        todo = todos.capture(text or todo_text(proposal), by_user=by_user)
        approvals.reject(proposal, by_user=by_user, note=f"Als Aufgabe übernommen: {todo.urn}")
        _record(proposal, by_user, step="todo", follow_up=str(todo.urn))
    return todo


@dataclass(frozen=True)
class Retry:
    """How the proposal's run would run again: same kind, name and inputs."""

    kind: str
    name: str
    inputs: dict
    hint_key: str
    origin_urn: str
    contexts: list
    chosen: bool = False
    own_task: bool = False  # the run was the task itself, not a step of an agent


def _task_of(urn: str) -> Task | None:
    try:
        parsed = URN.parse(urn)
    except InvalidURN:
        return None
    if (parsed.system, parsed.type) != ("jeeves", "task") or not parsed.id.isdigit():
        return None
    return Task.objects.filter(pk=int(parsed.id)).first()


def _hint_key(schema: dict) -> str:
    properties = (schema or {}).get("properties") or {}
    return next((k for k in HINT_KEYS if k in properties), "")


def retry_plan(proposal: Proposal) -> Retry | None:
    """``None`` if this proposal cannot run again here: not unclear, not from a skill or agent
    run, a Sentry analysis (it has its own) or a skill or agent that no longer loads."""
    return rerun_plan(proposal) if is_open(proposal) else None


def rerun_plan(proposal: Proposal) -> Retry | None:
    """How the proposal's run would run again, whatever the proposal's state."""
    if sentry.short_id_of(proposal):
        return None
    run = skill_run(proposal)
    if run is not None:
        if run.skill == settings.JEEVES_SOCIAL_SKILL:
            return None  # its texts belong to a SocialPost; "Social Media" suggests it anew
        try:
            schema = load_skill(run.skill).input_schema
        except SkillInvalid:
            return None
        kind, name = Task.Kind.SKILL, run.skill
    else:
        run = agent_run(proposal)
        if run is None:
            return None
        try:
            schema = load_agent(run.agent).input_schema
        except AgentInvalid:
            return None
        kind, name = Task.Kind.AGENT, run.agent
    key = _hint_key(schema)
    inputs = {k: v for k, v in (run.inputs or {}).items() if k not in HINT_KEYS}
    task = _task_of(run.task_urn)
    return Retry(
        kind=kind,
        name=name,
        inputs=inputs,
        hint_key=key,
        origin_urn=task.origin_urn if task is not None else "",
        contexts=list((task.contexts if task else None) or proposal.contexts or []),
        chosen=task.chosen if task is not None else False,
        own_task=task is not None and task.kind == kind,
    )


def retry(proposal: Proposal, *, hint: str = "", by_user) -> Task:
    """Run the proposal's skill or agent again with the same inputs and the person's hint;
    close the unclear proposal. The new proposal is approved as usual."""
    plan = retry_plan(proposal)
    hint = (hint or "").strip()[:HINT_MAX]
    with transaction.atomic():
        task = _submit_plan(plan, hint=hint, by_user=by_user)
        note = "Erneut versucht" + (f" mit Hinweis: {hint}" if hint and plan.hint_key else "")
        approvals.reject(proposal, by_user=by_user, note=f"{note} ({task.urn})"[:2000])
        _record(proposal, by_user, step="retry", follow_up=str(task.urn), hint=bool(hint))
    return task


def rerun(proposal: Proposal, *, hint: str, by_user) -> Task:
    """Run the proposal's skill again with the person's words and leave the proposal open; the
    chat replaces it when the new one exists (ADR 0146)."""
    return _submit_plan(rerun_plan(proposal), hint=hint.strip()[:HINT_MAX], by_user=by_user)


def _submit_plan(plan: Retry | None, *, hint: str, by_user) -> Task:
    if plan is None:
        raise OfferError("Das lässt sich hier nicht erneut versuchen.", reason="not_offered")
    inputs = dict(plan.inputs)
    if hint and plan.hint_key:
        inputs[plan.hint_key] = hint
    with transaction.atomic():
        running = Task.objects.filter(kind=plan.kind, name=plan.name, status__in=Task.OPEN)
        if plan.origin_urn:
            running = running.filter(origin_urn=plan.origin_urn)
        else:
            running = running.filter(inputs=plan.inputs)
        if running.exists():
            raise OfferError("Das läuft schon.", reason="already_running")
        return submit(
            plan.kind,
            plan.name,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=plan.origin_urn,
            contexts=plan.contexts,
            chosen=plan.chosen,
        )


def _record(proposal: Proposal, by_user, **details) -> None:
    audit.record(
        action="orchestration.unclear_followed_up",
        on_behalf_of=by_user,
        actor_user=by_user,
        object_urn=proposal.urn,
        skill=proposal.skill,
        contexts=list(proposal.contexts or []),
        details=details,
    )
