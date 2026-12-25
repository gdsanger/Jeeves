"""django-q schedules: system jobs plus agents with ``triggers.schedule`` (ADR 0026).

No cron jobs on the host (ADR 0002); ``manage.py sync_schedules`` runs on deploy.
"""

from __future__ import annotations

from django.conf import settings
from django_q.models import Schedule

from jeeves.agents.definition import valid_agents

PREFIX = "jeeves:"
SYSTEM = {
    "jeeves:recover": {
        "func": "jeeves.orchestration.jobs.recover",
        "schedule_type": Schedule.MINUTES,
        "minutes": 5,
        "cron": None,
        "args": None,
    },
    "jeeves:reindex": {
        "func": "jeeves.orchestration.jobs.reindex",
        "schedule_type": Schedule.MINUTES,
        "minutes": 10,
        "cron": None,
        "args": None,
    },
    "jeeves:matter-topics": {
        "func": "jeeves.orchestration.jobs.matter_topics",
        "schedule_type": Schedule.MINUTES,
        "minutes": 10,
        "cron": None,
        "args": None,
    },
    "jeeves:mail": {
        "func": "jeeves.orchestration.jobs.poll_mailboxes",
        "schedule_type": Schedule.MINUTES,
        "minutes": 5,
        "cron": None,
        "args": None,
    },
    "jeeves:notices": {
        "func": "jeeves.orchestration.jobs.poll_notices",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_NOTICES_INTERVAL_MINUTES,
        "cron": None,
        "args": None,
    },
    # Jeeves checks itself (ADR 0081); the interval is also the dashboard's staleness clock.
    "jeeves:health": {
        "func": "jeeves.orchestration.jobs.check_health",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_HEALTH_INTERVAL_MINUTES,
        "cron": None,
        "args": None,
    },
    # Web push to the person's devices (ADR 0082): no model call, one short HTTP call per
    # device and push, the short cluster timeout applies.
    "jeeves:push": {
        "func": "jeeves.orchestration.jobs.send_pushes",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_PUSH_INTERVAL_MINUTES,
        "cron": None,
        "args": None,
    },
    "jeeves:calendar": {
        "func": "jeeves.orchestration.jobs.sync_calendars",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_CALENDAR_INTERVAL_MINUTES,
        "cron": None,
        "args": None,
    },
    # Support cases follow their Agira issue (ADR 0097): reads only, no model call.
    "jeeves:support-agira": {
        "func": "jeeves.orchestration.jobs.track_support_agira",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_SUPPORT_AGIRA_INTERVAL_MINUTES,
        "cron": None,
        "args": None,
    },
    "jeeves:agira-merges": {
        "func": "jeeves.orchestration.jobs.reconcile_agira_merges",
        "schedule_type": Schedule.MINUTES,
        "minutes": 15,
        "cron": None,
        "args": None,
    },
    "jeeves:sync-sources": {
        "func": "jeeves.orchestration.jobs.sync_sources",
        "schedule_type": Schedule.MINUTES,
        "minutes": 15,
        "cron": None,
        "args": None,
    },
    # GitHub wiki pages and issues as context (ADR 0105): reads only, own time budget.
    "jeeves:sync-github": {
        "func": "jeeves.orchestration.jobs.sync_github",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_GITHUB_SYNC_MINUTES,
        "cron": None,
        "args": None,
    },
    "jeeves:sync-improvements": {
        "func": "jeeves.orchestration.jobs.sync_improvements",
        "schedule_type": Schedule.MINUTES,
        "minutes": settings.JEEVES_GITHUB_SYNC_MINUTES,
        "cron": None,
        "args": None,
    },
    "jeeves:experience": {
        "func": "jeeves.orchestration.jobs.condense_experience",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    # Sent Items for follow-ups (ADR 0079): no model call, the short cluster timeout applies.
    "jeeves:sent-mail": {
        "func": "jeeves.orchestration.jobs.poll_sent_mail",
        "schedule_type": Schedule.MINUTES,
        "minutes": 10,
        "cron": None,
        "args": None,
    },
    # Queues the reminder skill for due follow-ups; the skill runs in its own task.
    "jeeves:follow-ups": {
        "func": "jeeves.orchestration.jobs.draft_follow_ups",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    # Last month's energy report from Home Assistant (ADR 0100): a database check each hour,
    # one or two read calls once a month; nothing while the house is not set up.
    "jeeves:energy": {
        "func": "jeeves.orchestration.jobs.build_energy_report",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    # Social posts from the person's own website (ADR 0142): a database check each hour, one
    # page fetch when a post is due; the skill runs in its own task.
    "jeeves:social": {
        "func": "jeeves.orchestration.jobs.suggest_social_posts",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    # The weekly business review (ADR 0126): a database check each hour; a report is made
    # only for a person who switched it on, once per week, in the app only.
    "jeeves:weekly-review": {
        "func": "jeeves.orchestration.jobs.weekly_review",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    # Chat conversations past their retention (ADR 0146): a delete, no model call.
    "jeeves:chat-retention": {
        "func": "jeeves.orchestration.jobs.purge_chats",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
    "jeeves:expire-proposals": {
        "func": "jeeves.orchestration.jobs.expire_proposals",
        "schedule_type": Schedule.HOURLY,
        "minutes": None,
        "cron": None,
        "args": None,
    },
}


def _backup() -> dict:
    """Daily database backup (ADR 0044). Its own task timeout travels in ``q_options``; the
    schedule exists even while the backup is not set up, the job then returns at once."""
    return {
        "func": "jeeves.orchestration.backup.run_backup",
        "schedule_type": Schedule.CRON,
        "minutes": None,
        "cron": settings.JEEVES_BACKUP_CRON,
        "args": None,
        "kwargs": repr({"q_options": {"timeout": settings.JEEVES_BACKUP_TASK_TIMEOUT}}),
    }


def _briefing() -> dict:
    """The morning briefing (ADR 0080), weekdays at 8 in Europe/Berlin by default. No model
    call and at most one Graph write: the short cluster timeout applies."""
    return {
        "func": "jeeves.orchestration.jobs.run_briefing",
        "schedule_type": Schedule.CRON,
        "minutes": None,
        "cron": settings.JEEVES_BRIEFING_CRON,
        "args": None,
    }


def wanted() -> dict[str, dict]:
    schedules = {**SYSTEM, "jeeves:backup": _backup(), "jeeves:briefing": _briefing()}
    for agent in valid_agents():
        if agent.schedule:
            schedules[f"{PREFIX}agent:{agent.name}"] = {
                "func": "jeeves.orchestration.jobs.fire_schedule",
                "schedule_type": Schedule.CRON,
                "minutes": None,
                "cron": agent.schedule,
                "args": repr(agent.name),
            }
    return schedules


def sync() -> tuple[int, int, int]:
    created = updated = 0
    target = wanted()
    for name, fields in target.items():
        _, was_created = Schedule.objects.update_or_create(
            name=name, defaults={"kwargs": None, **fields, "repeats": -1}
        )
        created += was_created
        updated += not was_created
    removed, _ = (
        Schedule.objects.filter(name__startswith=PREFIX).exclude(name__in=list(target)).delete()
    )
    return created, updated, removed
