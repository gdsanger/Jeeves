"""Read-only figures for the dashboard (ADR 0027). Nothing here changes state."""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.ai import gateway
from jeeves.approvals.models import Proposal
from jeeves.connections.health import overview

from . import backup
from .models import Autonomy, Task
from .notices import open_notices


def _today_start():
    today = timezone.localdate()
    return timezone.make_aware(
        timezone.datetime(today.year, today.month, today.day), timezone.get_current_timezone()
    )


def core(user) -> dict:
    """State of the butler core: paused, needs you, working or at your service."""
    paused = Autonomy.current().paused
    tasks = Task.objects.filter(on_behalf_of=user)
    working = tasks.filter(status__in=(Task.Status.QUEUED, Task.Status.RUNNING)).count()
    held = tasks.filter(status=Task.Status.HELD).count()
    needs = Proposal.objects.filter(on_behalf_of=user, status__in=Proposal.OPEN).count()
    needs += open_notices(user).count()
    done_today = tasks.filter(status=Task.Status.DONE, finished_at__gte=_today_start()).count()
    if paused:
        state = "paused"
    elif working:
        state = "working"
    elif needs:
        state = "needs"
    else:
        state = "idle"
    return {
        "state": state,
        "paused": paused,
        "working": working,
        "held": held,
        "needs": needs,
        "done_today": done_today,
    }


def running(user, limit: int = 6) -> list[dict]:
    tasks = list(Task.objects.filter(on_behalf_of=user, status__in=Task.OPEN)[:limit])
    runs = {
        str(run.urn): run
        for run in AgentRun.objects.filter(task_urn__in=[str(t.urn) for t in tasks])
    }
    return [{"task": t, "agent_run": runs.get(t.run_urn)} for t in tasks]


def due_soon(user, limit: int = 5) -> list[Proposal]:
    """Open proposals that expire by the end of tomorrow (Europe/Berlin)."""
    end = _today_start() + timedelta(days=2)
    return list(
        Proposal.objects.filter(
            on_behalf_of=user, status__in=Proposal.OPEN, expires_at__lt=end
        ).order_by("expires_at")[:limit]
    )


def systems() -> dict:
    return {
        "ai": gateway.health(),
        "connections": overview(),
        "cost_today": gateway.today_eur(),
        "cost_month": gateway.month_to_date_eur(),
        "budget": settings.JEEVES_AI_MONTHLY_BUDGET_EUR,
        "backup": backup.status(),
    }
