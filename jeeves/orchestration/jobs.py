"""django-q entry points (ADR 0002, 0026). Each job makes at most one model call."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone
from django_q.exceptions import TimeoutException

from jeeves.agents import runner as agents
from jeeves.agents.models import AgentRun
from jeeves.ai import budget
from jeeves.approvals import service as approvals
from jeeves.context import service as context
from jeeves.core.principal import principal
from jeeves.core.urn import URN
from jeeves.memory import service as memory
from jeeves.skills.models import SkillRun
from jeeves.skills.runner import run_skill
from jeeves.storage.models import Upload

from . import (
    archive,
    briefing,
    calendar,
    capability_assessments,
    capability_checks,
    casework,
    chat,
    chat_runs,
    commitment_candidates,
    decisions,
    follow_ups,
    health,
    improvement_tracking,
    mail,
    matter_writing,
    matters,
    noise,
    notices,
    push,
    reconcile,
    sentry,
    service,
    skill_authoring,
    social_posts,
    support,
    support_agira,
    todos,
    vision,
    web_research,
)
from .models import Task


def _claim(task_id: int) -> Task | None:
    """Move a queued task to running. Returns ``None`` if someone else already did."""
    with transaction.atomic():
        task = Task.objects.select_for_update().filter(pk=task_id).first()
        if task is None or task.status != Task.Status.QUEUED:
            return None
        if task.autonomous and service.is_paused():
            task.status = Task.Status.HELD
            task.save(update_fields=["status", "updated_at"])
            return None
        task.status = Task.Status.RUNNING
        task.attempts += 1
        task.started_at = task.started_at or timezone.now()
        task.save()
    return task


def _auto_approve(_task: Task) -> bool:
    return not service.is_paused()


def run_task(task_id: int) -> None:
    task = _claim(task_id)
    if task is None:
        return
    with budget.job_scope(str(task.urn), background=task.autonomous):
        if task.kind == Task.Kind.SKILL:
            _run_skill_task(task)
        elif task.kind == Task.Kind.RESEARCH:
            _run_research_task(task)
        elif task.kind == Task.Kind.CHAT:
            _run_chat_step(task)
        elif task.kind == Task.Kind.CAPABILITY:
            if task.name == capability_assessments.NAME:
                capability_assessments.run(task)
            else:
                capability_checks.run(task)
        else:
            _start_agent_task(task)


def _run_skill_task(task: Task) -> None:
    try:
        run = run_skill(
            task.name,
            task.inputs,
            on_behalf_of=task.on_behalf_of,
            task_urn=str(task.urn),
            contexts=task.contexts,
            source_urn=task.origin_urn,
            auto_approve=_auto_approve(task),
            chosen=task.chosen,
        )
    except TimeoutException:
        # Escapes ``except Exception`` (SystemExit subclass). Leave a terminal state.
        SkillRun.objects.filter(task_urn=str(task.urn), status=SkillRun.Status.RUNNING).update(
            status=SkillRun.Status.ERROR, error_type="timeout", finished_at=timezone.now()
        )
        service.finish_task(task, status=Task.Status.FAILED, error_type="timeout")
        if task.followup == Task.Followup.QUALIFY_TODO:
            todos.apply_qualification(task, None)
        if task.followup == Task.Followup.READ_UPLOAD:
            vision.apply_reading(task, None)
            chat.file_read(task.origin_urn)
        if task.followup == Task.Followup.SUPPORT_CASE:
            support.apply_analysis(task, None)
        if task.followup == Task.Followup.AUTHOR_SKILL:
            skill_authoring.apply_round(task, None)
        raise
    task.run_urn = str(run.urn)
    archive_failed = False
    if task.followup == Task.Followup.RANK_SUGGESTIONS and run.status == SkillRun.Status.OK:
        service.apply_ranking(task.origin_urn, run.result)
    if task.followup == Task.Followup.QUALIFY_TODO:
        todos.apply_qualification(task, run)
    if task.followup == Task.Followup.READ_UPLOAD:
        vision.apply_reading(task, run)
        chat.file_read(task.origin_urn)
    if task.followup == Task.Followup.SUPPORT_CASE:
        support.apply_analysis(task, run)
    if task.followup == Task.Followup.ARCHIVE_UPLOAD:
        archived = archive.apply_archive(task, run)
        archive_failed = run.status != SkillRun.Status.ERROR and not archived
    if task.followup == Task.Followup.AUTHOR_SKILL:
        skill_authoring.apply_round(task, run)
    if task.followup == Task.Followup.MATTER_MAIL:
        matter_writing.apply_mail(task, run)
    if task.followup == Task.Followup.EXTRACT_COMMITMENTS:
        commitment_candidates.apply_extraction(task, run)
    if task.followup == Task.Followup.SOCIAL_POST:
        social_posts.apply_post(task, run)
    # Extraction worked but nothing was archived (source missing or removed): a failed task.
    failed = run.status == SkillRun.Status.ERROR or archive_failed
    with transaction.atomic():
        # Together: a dismissal without a finished task would be analysed again by recovery.
        if task.name == sentry.SKILL and run.status == SkillRun.Status.OK:
            sentry.apply_no_action(task, run)
        service.finish_task(
            task,
            status=Task.Status.FAILED if failed else Task.Status.DONE,
            result_status=run.status,
            error_type=(run.error_type if run.status == SkillRun.Status.ERROR else "archive_failed")
            if failed
            else "",
        )
    chat_runs.replace_revised(task)
    # An unclear run about a mail or file is worked to its end (ADR 0101).
    casework.autostart(task, run)


def _run_chat_step(task: Task) -> None:
    try:
        chat.run_step(task)
    except TimeoutException:
        chat.fail(task, "timeout")
        raise
    except Exception:
        chat.fail(task, "step_failed")
        raise


def chat_step(task_id: int) -> None:
    """The next job of a chat reply (ADR 0146): one tool or one model call."""
    task = Task.objects.filter(pk=task_id, status=Task.Status.RUNNING).first()
    if task is None:
        return
    with budget.job_scope(str(task.urn), background=False):
        _run_chat_step(task)


def purge_chats() -> None:
    chat.purge()


def _run_research_task(task: Task) -> None:
    """One read-only Agent SDK session (ADR 0057). It never writes, but it is never restarted
    automatically either: a second session would cost again."""
    try:
        support.run_research(task)
    except TimeoutException:
        support.research_interrupted(task, "timeout")
        service.finish_task(task, status=Task.Status.FAILED, error_type="timeout")
        raise


def _start_agent_task(task: Task) -> None:
    run = agents.start(
        task.name,
        task.inputs,
        on_behalf_of=task.on_behalf_of,
        task_urn=str(task.urn),
        contexts=task.contexts,
    )
    task.run_urn = str(run.urn)
    task.save(update_fields=["run_urn", "updated_at"])
    _after_agent_job(task, run)


def _after_agent_job(task: Task, run: AgentRun) -> None:
    if run.phase == AgentRun.Phase.DONE:
        failed = run.status == AgentRun.Status.ERROR
        service.finish_task(
            task,
            status=Task.Status.FAILED if failed else Task.Status.DONE,
            result_status=run.status,
            error_type=run.error_type if failed else "",
        )
        if task.followup == Task.Followup.WEB_RESEARCH:
            web_research.apply(task)
        # A finished case carries its unclear origin; an unclear run starts one (ADR 0101).
        casework.finished(task, run)
        casework.autostart(task, run)
    else:
        service._enqueue(service.JOB_AGENT_STEP, run.pk)


def agent_step(agent_run_id: int) -> None:
    """One step of an agent: a decision or a skill run, then queue the next job."""
    run = AgentRun.objects.filter(pk=agent_run_id).first()
    if run is None or run.phase == AgentRun.Phase.DONE:
        return
    task = Task.objects.get(pk=int(URN.parse(run.task_urn).id))
    if task.status == Task.Status.CANCELLED:
        casework.finished(task, agents.fail(run, "cancelled"))
        return
    if task.status != Task.Status.RUNNING:
        return
    if task.autonomous and service.is_paused():
        task.status = Task.Status.HELD
        task.save(update_fields=["status", "updated_at"])
        return
    try:
        with budget.job_scope(str(task.urn), background=task.autonomous):
            if run.phase == AgentRun.Phase.DECIDE:
                run = agents.decide(run)
            else:
                run = agents.run_step(run, auto_approve=_auto_approve(task))
            # An archive step only read the fields; code archives the file.
            archive.apply_steps(task, run)
    except TimeoutException:
        # Terminal, never restarted: the step may have written.
        run = agents.fail(run, "timeout")
        service.finish_task(task, status=Task.Status.FAILED, error_type="timeout")
        if task.followup == Task.Followup.WEB_RESEARCH:
            web_research.apply(task)
        casework.finished(task, run)
        raise
    except Exception:
        # A bug in a step must not leave the run "running" until recovery restarts it into
        # the same bug: end it now, visibly, and let django-q record the traceback.
        run = AgentRun.objects.get(pk=run.pk)
        if run.phase != AgentRun.Phase.DONE:
            run = agents.fail(run, "step_failed")
        service.finish_task(task, status=Task.Status.FAILED, error_type="step_failed")
        if task.followup == Task.Followup.WEB_RESEARCH:
            web_research.apply(task)
        casework.finished(task, run)
        raise
    # The triage may have sorted the mail as advertising, spam or a routine notice (ADR 0072).
    noise.sweep(task_urn=run.task_urn)
    task.refresh_from_db()
    if task.status == Task.Status.CANCELLED and run.phase != AgentRun.Phase.DONE:
        casework.finished(task, agents.fail(run, "cancelled"))
        return
    _after_agent_job(task, run)


def fire_schedule(agent_name: str) -> None:
    """Scheduled trigger of an agent (django-q schedule, see ``sync_schedules``)."""
    service.submit(
        Task.Kind.AGENT,
        agent_name,
        {"scheduled_at": timezone.now().isoformat()},
        on_behalf_of=principal(),
        origin=Task.Origin.SCHEDULE,
        origin_urn=f"jeeves:schedule:{agent_name}",
    )


def recover() -> None:
    service.recover()


def expire_proposals() -> None:
    approvals.expire_due()


def index_upload(upload_id: int) -> None:
    upload = Upload.objects.filter(pk=upload_id).first()
    if upload is not None:
        context.index_upload(upload)
        if vision.read_upload(upload) is None:
            # Read (or nothing to read): the offers are ranked on the content now and the file
            # is compared with the open matters (ADR 0094). A scan waits for vision first.
            looked_at(upload)
        chat.file_read(str(upload.urn))


def looked_at(upload) -> None:
    """What follows once Jeeves knows what an upload offered in the dock says (ADR 0094)."""
    if not service.has_offers(str(upload.urn)):
        return  # a mail's attachment, a file on a matter or a support case: nothing offered
    service.rank_upload_offers(upload)
    matters.suggest_upload(upload)


def reindex() -> None:
    context.reindex_pending()


def matter_topics() -> None:
    matters.check_topics()


def sync_sources() -> None:
    context.sync_sources()


def sync_github() -> None:
    context.sync_github()


def sync_improvements() -> None:
    improvement_tracking.sync()


def condense_experience() -> None:
    memory.condense_experience()
    # Decisions by skill version (ADR 0116), from the same audit log, by code.
    decisions.rebuild_recent()
    # Repeated, consistent decisions become rule suggestions (ADR 0127); nothing is activated.
    from . import learned_rules

    learned_rules.detect_all()
    # Facts without a vector (host was down, older facts) are embedded here, one batch an
    # hour, so the memory page can point out similar facts (ADR 0050).
    memory.embed_pending_facts()


def poll_mailboxes() -> None:
    mail.poll_mailboxes()


def poll_notices() -> None:
    notices.poll_notices()


def build_energy_report() -> None:
    from . import house

    house.run_energy()


def check_health() -> None:
    health.run()


def sync_calendars() -> None:
    calendar.sync_calendars()


def weekly_review() -> None:
    from . import weekly_review as review

    review.run_scheduled()


def suggest_social_posts() -> None:
    social_posts.run_scheduled()


def run_briefing() -> None:
    briefing.run_briefing()


def reconcile_agira_merges() -> None:
    reconcile.reconcile_agira_merges()


def track_support_agira() -> None:
    support_agira.run()


def track_support_agira_case(case_id: int) -> None:
    support_agira.track_one(case_id)


def ingest_mail(mail_id: int) -> None:
    mail.ingest_mail(mail_id)


def poll_sent_mail() -> None:
    follow_ups.poll_sent()


def record_sent(sent_id: int) -> None:
    follow_ups.record_sent(sent_id)


def draft_follow_ups() -> None:
    follow_ups.draft_due()


def send_pushes() -> None:
    push.run()
