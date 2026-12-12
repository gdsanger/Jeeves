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

from jeeves.agents.definition import valid_agents
from jeeves.agents.models import AgentRun
from jeeves.agents.runner import reset_interrupted_step
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.core.urn import URN
from jeeves.skills.models import SkillRun

from .models import Autonomy, Event, Task

JOB_RUN_TASK = "jeeves.orchestration.jobs.run_task"
JOB_AGENT_STEP = "jeeves.orchestration.jobs.agent_step"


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
