"""The orchestrator: the only way work gets started (ADR 0026).

Events, user requests and schedules become tasks; tasks become skill or agent runs. Jobs run on
django-q2, one model call per job. Nothing calls ``run_skill`` or the agent runner except this
package (contract test ``EveryRunHasATaskContract``).
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_q.tasks import async_task

from jeeves.agents.definition import AgentInvalid, valid_agents
from jeeves.agents.definition import load as load_agent
from jeeves.agents.models import AgentRun
from jeeves.agents.runner import reset_interrupted_step
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.core.urn import URN
from jeeves.skills.definition import SkillInvalid, valid_skills
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun

from .archive import followup_for
from .models import Autonomy, Event, Suggestion, Task, Todo

SUGGESTIONS_SHOWN = 3
# Offers for a todo are shown with the todo, not in the dock (ADR 0042).
TODO_URN_PREFIX = "jeeves:todo:"

JOB_RUN_TASK = "jeeves.orchestration.jobs.run_task"
JOB_AGENT_STEP = "jeeves.orchestration.jobs.agent_step"
JOB_INDEX_UPLOAD = "jeeves.orchestration.jobs.index_upload"


def _enqueue(func: str, *args) -> None:
    """Queue a job once the surrounding transaction has committed."""
    transaction.on_commit(lambda: async_task(func, *args, timeout=settings.LLM_TASK_TIMEOUT_MAX))


def is_paused() -> bool:
    return Autonomy.current().paused


def submit(
    kind: str,
    name: str,
    inputs: dict,
    *,
    on_behalf_of,
    origin: str,
    origin_urn: str = "",
    contexts=(),
    followup: str = "",
) -> Task:
    """Create a task and queue it. While paused, autonomous tasks are held."""
    if origin_urn:
        URN.parse(str(origin_urn))
    task = Task(
        kind=kind,
        name=name,
        inputs=inputs,
        origin=origin,
        origin_urn=str(origin_urn),
        contexts=list(contexts),
        on_behalf_of=on_behalf_of,
        status=Task.Status.QUEUED,
        followup=followup,
    )
    if task.autonomous and is_paused():
        task.status = Task.Status.HELD
    with transaction.atomic():
        task.save()
        audit.record(
            action="orchestration.task_submitted",
            on_behalf_of=on_behalf_of,
            actor_user=on_behalf_of if origin == Task.Origin.USER else None,
            object_urn=task.urn,
            skill=f"{kind}:{name}",
            contexts=task.contexts,
            details={"origin": origin, "origin_urn": task.origin_urn, "status": task.status},
        )
        if task.status == Task.Status.QUEUED:
            _enqueue(JOB_RUN_TASK, task.pk)
    return task


def accept_event(
    *,
    source: str,
    external_id: str,
    type: str,
    on_behalf_of,
    occurred_at=None,
    object_urn: str = "",
    payload: dict | None = None,
    contexts=(),
) -> tuple[Event, bool]:
    """Accept an event once; a repeated ``(source, external_id)`` returns the first one.

    A new event starts one task per agent whose ``triggers.events`` lists its type.
    """
    if object_urn:
        URN.parse(str(object_urn))
    try:
        with transaction.atomic():
            event = Event.objects.create(
                source=source,
                external_id=external_id,
                type=type,
                occurred_at=occurred_at or timezone.now(),
                object_urn=str(object_urn),
                payload=payload or {},
            )
    except IntegrityError:
        return Event.objects.get(source=source, external_id=external_id), False
    audit.record(
        action="orchestration.event_accepted",
        on_behalf_of=on_behalf_of,
        object_urn=event.urn,
        details={"source": source, "type": type, "object_urn": event.object_urn},
    )
    for agent in valid_agents():
        if type in agent.events:
            submit(
                Task.Kind.AGENT,
                agent.name,
                {"event": {"type": type, "object_urn": event.object_urn, **event.payload}},
                on_behalf_of=on_behalf_of,
                origin=Task.Origin.EVENT,
                origin_urn=str(event.urn),
                contexts=contexts,
            )
    return event, True


def _set_paused(paused: bool, by_user) -> Autonomy:
    with transaction.atomic():
        autonomy = Autonomy.objects.select_for_update().get(pk=Autonomy.current().pk)
        if autonomy.paused == paused:
            return autonomy
        autonomy.paused = paused
        autonomy.changed_at = timezone.now()
        autonomy.changed_by = by_user
        autonomy.save()
        audit.record(
            action="orchestration.paused" if paused else "orchestration.resumed",
            on_behalf_of=by_user,
            actor_user=by_user,
        )
    return autonomy


def pause(*, by_user) -> Autonomy:
    """Emergency stop: hold autonomous work. Running jobs finish their current step."""
    return _set_paused(True, by_user)


def resume(*, by_user) -> Autonomy:
    """Lift the emergency stop and queue every held task again."""
    autonomy = _set_paused(False, by_user)
    with transaction.atomic():
        for task in Task.objects.select_for_update().filter(status=Task.Status.HELD):
            continue_task(task)
    return autonomy


def continue_task(task: Task) -> None:
    """Queue the next job for a held or interrupted task."""
    agent_run = agent_run_of(task)
    if agent_run is not None and agent_run.phase != AgentRun.Phase.DONE:
        task.status = Task.Status.RUNNING
        task.save(update_fields=["status", "updated_at"])
        _enqueue(JOB_AGENT_STEP, agent_run.pk)
    else:
        task.status = Task.Status.QUEUED
        task.save(update_fields=["status", "updated_at"])
        _enqueue(JOB_RUN_TASK, task.pk)


def agent_run_of(task: Task) -> AgentRun | None:
    if task.kind != Task.Kind.AGENT or not task.run_urn:
        return None
    return AgentRun.objects.filter(pk=int(URN.parse(task.run_urn).id)).first()


def cancel(task: Task, *, by_user) -> Task:
    """Cancel a task that has not finished. A running agent stops before its next step."""
    with transaction.atomic():
        task = Task.objects.select_for_update().get(pk=task.pk)
        if task.status not in Task.OPEN:
            return task
        task.status = Task.Status.CANCELLED
        task.finished_at = timezone.now()
        task.save()
        audit.record(
            action="orchestration.task_cancelled",
            on_behalf_of=task.on_behalf_of,
            actor_user=by_user,
            object_urn=task.urn,
        )
    return task


def finish_task(task: Task, *, status: str, result_status: str = "", error_type: str = "") -> Task:
    task.status = status
    task.result_status = result_status
    task.error_type = error_type
    task.finished_at = timezone.now()
    task.save()
    audit.record(
        action="orchestration.task_finished",
        on_behalf_of=task.on_behalf_of,
        outcome=AuditEntry.Outcome.OK if status == Task.Status.DONE else AuditEntry.Outcome.FAILED,
        object_urn=task.urn,
        skill=f"{task.kind}:{task.name}",
        contexts=task.contexts,
        details={"result_status": result_status, "error_type": error_type, "run": task.run_urn},
    )
    return task


def _stale_before(now):
    seconds = settings.Q_CLUSTER["retry"] + settings.JEEVES_RECOVERY_MARGIN_SECONDS
    return now - timedelta(seconds=seconds)


def _skill_task_wrote(task: Task) -> bool:
    from jeeves.approvals.models import ActionExecution

    ids = [
        int(URN.parse(urn).id)
        for urn in SkillRun.objects.filter(task_urn=str(task.urn))
        .exclude(proposal_urn="")
        .values_list("proposal_urn", flat=True)
    ]
    return ActionExecution.wrote(ids)


def recover(now=None) -> int:
    """Resume work interrupted by a restart. Runs as a django-q schedule.

    A task whose last sign of life is older than the Q retry window is interrupted. If it
    already wrote, it fails and goes to a human; otherwise it is started again, up to
    ``JEEVES_TASK_MAX_ATTEMPTS``. Returns the number of tasks touched.
    """
    now = now or timezone.now()
    stale = _stale_before(now)
    touched = 0
    with transaction.atomic():
        for task in Task.objects.select_for_update().filter(
            status=Task.Status.QUEUED, updated_at__lt=stale
        ):
            # Job lost (e.g. broker reset). Running it twice is harmless: run_task only starts
            # a task that is still queued.
            task.save(update_fields=["updated_at"])
            _enqueue(JOB_RUN_TASK, task.pk)
            touched += 1
        for task in Task.objects.select_for_update().filter(status=Task.Status.RUNNING):
            agent_run = agent_run_of(task)
            last_sign = agent_run.updated_at if agent_run else task.updated_at
            if last_sign >= stale:
                continue
            touched += 1
            if agent_run is not None:
                _recover_agent_task(task, agent_run)
            elif task.kind == Task.Kind.RESEARCH:
                # Never restarted: a second session would cost again (ADR 0057).
                from .support import research_interrupted

                research_interrupted(task, "interrupted")
                _interrupted(task, "interrupted")
            else:
                _recover_skill_task(task)
    return touched


def _interrupted(task: Task, error_type: str) -> None:
    finish_task(task, status=Task.Status.FAILED, error_type=error_type)


def _recover_skill_task(task: Task) -> None:
    if _skill_task_wrote(task):
        _interrupted(task, "interrupted_after_write")
        return
    SkillRun.objects.filter(task_urn=str(task.urn), status=SkillRun.Status.RUNNING).update(
        status=SkillRun.Status.ERROR, error_type="interrupted", finished_at=timezone.now()
    )
    if task.attempts >= settings.JEEVES_TASK_MAX_ATTEMPTS:
        _interrupted(task, "interrupted")
        return
    task.status = Task.Status.QUEUED
    task.save(update_fields=["status", "updated_at"])
    _enqueue(JOB_RUN_TASK, task.pk)


def _recover_agent_task(task: Task, agent_run: AgentRun) -> None:
    from jeeves.agents.runner import fail

    if agent_run.has_written or not reset_interrupted_step(agent_run):
        fail(agent_run, "interrupted_after_write")
        _interrupted(task, "interrupted_after_write")
        return
    if task.attempts >= settings.JEEVES_TASK_MAX_ATTEMPTS:
        fail(agent_run, "interrupted")
        _interrupted(task, "interrupted")
        return
    task.attempts += 1
    task.save(update_fields=["attempts", "updated_at"])
    _enqueue(JOB_AGENT_STEP, agent_run.pk)


# Quick actions and suggestions (ADR 0027)


class OfferError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def quick_actions() -> list[dict]:
    """Skills and agents marked ``quick_action``; they run without inputs."""
    offers = [
        {"kind": Task.Kind.SKILL, "name": s.name, "label": s.label}
        for s in valid_skills()
        if s.quick_action
    ]
    offers += [
        {"kind": Task.Kind.AGENT, "name": a.name, "label": a.label}
        for a in valid_agents()
        if a.quick_action
    ]
    return sorted(offers, key=lambda o: o["label"].lower())


def run_quick_action(kind: str, name: str, *, by_user) -> Task:
    """Start a quick action. Only names marked ``quick_action`` are accepted."""
    try:
        definition = load_skill(name) if kind == Task.Kind.SKILL else load_agent(name)
    except (SkillInvalid, AgentInvalid) as exc:
        raise OfferError(f"{kind} {name!r} is not available.", reason="unknown") from exc
    if kind not in (Task.Kind.SKILL, Task.Kind.AGENT) or not definition.quick_action:
        raise OfferError(f"{kind} {name!r} is not a quick action.", reason="not_offered")
    return submit(kind, name, {}, on_behalf_of=by_user, origin=Task.Origin.USER)


def upload_candidates() -> list:
    return [s for s in valid_skills() if "upload" in s.suggest_for]


def upload_inputs(upload) -> dict:
    """The inputs of an upload skill, built by code from the stored upload, never by a model."""
    return {
        "upload_urn": str(upload.urn),
        "filename": upload.original_name,
        "content_type": upload.content_type,
    }


def offer_for_upload(upload, *, by_user) -> list[Suggestion]:
    """AI-first upload: offer every skill that declares ``suggest_for: [upload]``.

    The suggestions exist at once in a fixed order; with two or more candidates a ranking
    skill (``JEEVES_SUGGESTION_SKILL``) orders them in the background. The model only ranks:
    it cannot add a skill, and the inputs are built here, from the upload. A new upload replaces
    older open offers for files; offers for todos stay (each todo keeps its own).
    """
    inputs = upload_inputs(upload)
    with transaction.atomic():
        Suggestion.objects.filter(on_behalf_of=by_user, status=Suggestion.Status.OFFERED).exclude(
            source_urn=str(upload.urn)
        ).exclude(source_urn__startswith=TODO_URN_PREFIX).update(
            status=Suggestion.Status.DISMISSED, decided_at=timezone.now()
        )
        return offer(
            str(upload.urn),
            upload_candidates(),
            inputs=inputs,
            ranking_inputs={**inputs, "size": upload.size},
            instruction=True,
            by_user=by_user,
        )


def offer(
    source: str,
    candidates,
    *,
    inputs: dict,
    ranking_inputs: dict | None,
    instruction: bool,
    by_user,
) -> list[Suggestion]:
    """Offer ``candidates`` (skills from declarations) for ``source`` and, with two or more and
    ``ranking_inputs``, queue the ranking skill. ``inputs`` are built by the caller from the
    source, never by a model; with ``instruction`` each suggestion also carries its label as
    instruction."""
    created = []
    with transaction.atomic():
        for rank, skill in enumerate(candidates):
            suggestion, was_created = Suggestion.objects.get_or_create(
                source_urn=source,
                name=skill.name,
                defaults={
                    "kind": Task.Kind.SKILL,
                    "label": skill.label,
                    "inputs": {**inputs, "instruction": skill.label} if instruction else inputs,
                    "rank": rank,
                    "on_behalf_of": by_user,
                },
            )
            if not was_created and suggestion.status != Suggestion.Status.OFFERED:
                suggestion.status = Suggestion.Status.OFFERED
                suggestion.decided_at = None
                suggestion.save(update_fields=["status", "decided_at"])
            created.append(suggestion)
        ranking_skill = settings.JEEVES_SUGGESTION_SKILL
        if len(candidates) >= 2 and ranking_skill and ranking_inputs is not None:
            submit(
                Task.Kind.SKILL,
                ranking_skill,
                {
                    **ranking_inputs,
                    "candidates": [
                        {"skill": c.name, "label": c.label, "description": c.description}
                        for c in candidates
                    ],
                },
                on_behalf_of=by_user,
                origin=Task.Origin.USER,
                origin_urn=source,
                followup=Task.Followup.RANK_SUGGESTIONS,
            )
    return created


def rerank_offers(source_urn: str, *, by_user) -> Task | None:
    """Rank the still offered suggestions for a source again, e.g. once vision has read an
    image (ADR 0047). Only skills that are offered and still declare themselves take part."""
    ranking_skill = settings.JEEVES_SUGGESTION_SKILL
    offered = Suggestion.objects.filter(
        source_urn=source_urn, on_behalf_of=by_user, status=Suggestion.Status.OFFERED
    )
    if not ranking_skill or offered.count() < 2:
        return None
    first = offered.order_by("rank").first()
    names = set(offered.values_list("name", flat=True))
    candidates = [s for s in valid_skills() if s.name in names]
    if len(candidates) < 2:
        return None
    base = {k: v for k, v in first.inputs.items() if k != "instruction"}
    return submit(
        Task.Kind.SKILL,
        ranking_skill,
        {
            **base,
            "candidates": [
                {"skill": c.name, "label": c.label, "description": c.description}
                for c in candidates
            ],
        },
        on_behalf_of=by_user,
        origin=Task.Origin.USER,
        origin_urn=source_urn,
        followup=Task.Followup.RANK_SUGGESTIONS,
    )


def apply_ranking(source_urn: str, result) -> int:
    """Reorder offered suggestions by a ranking result. Unknown names are ignored.

    Returns how many suggestions were ranked.
    """
    if not isinstance(result, dict) or not isinstance(result.get("ranking"), list):
        return 0
    offered = {
        s.name: s
        for s in Suggestion.objects.filter(source_urn=source_urn, status=Suggestion.Status.OFFERED)
    }
    ranked = 0
    seen = set()
    for entry in result["ranking"]:
        if not isinstance(entry, dict):
            continue
        suggestion = offered.get(entry.get("skill"))
        if suggestion is None or suggestion.name in seen:
            continue
        seen.add(suggestion.name)
        suggestion.rank = ranked
        suggestion.reason = str(entry.get("reason") or "")[:200]
        suggestion.save(update_fields=["rank", "reason"])
        ranked += 1
    for suggestion in offered.values():
        if suggestion.name not in seen:
            suggestion.rank = ranked
            suggestion.save(update_fields=["rank"])
            ranked += 1
    return len(seen)


def offered_suggestions(user) -> list[Suggestion]:
    """Open offers for the dock (uploads); offers for a todo stay with the todo."""
    return list(
        Suggestion.objects.filter(on_behalf_of=user, status=Suggestion.Status.OFFERED).exclude(
            source_urn__startswith=TODO_URN_PREFIX
        )[:SUGGESTIONS_SHOWN]
    )


def accept_suggestion(suggestion: Suggestion, *, by_user) -> Task:
    """A click turns the suggestion into a user task; the other offers for it are dismissed."""
    with transaction.atomic():
        suggestion = Suggestion.objects.select_for_update().get(pk=suggestion.pk)
        if suggestion.status != Suggestion.Status.OFFERED:
            raise OfferError("Suggestion is no longer offered.", reason="not_offered")
        task = submit(
            suggestion.kind,
            suggestion.name,
            suggestion.inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=suggestion.source_urn,
            followup=_suggestion_followup(suggestion),
        )
        now = timezone.now()
        suggestion.status = Suggestion.Status.ACCEPTED
        suggestion.task_urn = str(task.urn)
        suggestion.decided_at = now
        suggestion.save()
        Suggestion.objects.filter(
            source_urn=suggestion.source_urn, status=Suggestion.Status.OFFERED
        ).update(status=Suggestion.Status.DISMISSED, decided_at=now)
        if suggestion.source_urn.startswith(TODO_URN_PREFIX):
            _hand_over_todo(suggestion.source_urn, task, now)
        audit.record(
            action="orchestration.suggestion_accepted",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=suggestion.urn,
            skill=f"{suggestion.kind}:{suggestion.name}",
            details={"task": str(task.urn), "source": suggestion.source_urn},
        )
    return task


def _suggestion_followup(suggestion: Suggestion) -> str:
    """The code that applies the result of a skill started from a suggestion, if any."""
    if suggestion.kind != Task.Kind.SKILL:
        return ""
    return followup_for(suggestion.name)


def _hand_over_todo(todo_urn: str, task: Task, now) -> None:
    """A todo whose suggestion was accepted is handed over: the hand-over skill runs and its
    proposal waits in the inbox. The todo can be reopened if the proposal is rejected."""
    todo_id = todo_urn.removeprefix(TODO_URN_PREFIX)
    if todo_id.isdigit():
        Todo.objects.filter(pk=int(todo_id), status=Todo.Status.OPEN).update(
            status=Todo.Status.HANDED_OVER, task_urn=str(task.urn), closed_at=now
        )


def dismiss_suggestions(source_urn: str, *, by_user) -> int:
    return Suggestion.objects.filter(
        source_urn=source_urn, on_behalf_of=by_user, status=Suggestion.Status.OFFERED
    ).update(status=Suggestion.Status.DISMISSED, decided_at=timezone.now())


def index_upload(upload) -> None:
    """Queue text extraction and indexing of an upload (ADR 0028)."""
    _enqueue(JOB_INDEX_UPLOAD, upload.pk)
