"""Read-only figures for the dashboard (ADR 0027). Nothing here changes state."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from jeeves.agents.models import AgentRun
from jeeves.ai import gateway
from jeeves.approvals.models import Proposal
from jeeves.connections.health import overview

from . import backup, calendar
from .models import Autonomy, CalendarEvent, Task, Todo
from .notices import WATCHES, board_notices, open_notices, watch_ready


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


def systems() -> dict:
    return {
        "ai": gateway.health(),
        "connections": overview(),
        "cost_today": gateway.today_eur(),
        "cost_month": gateway.month_to_date_eur(),
        "budget": settings.JEEVES_AI_MONTHLY_BUDGET_EUR,
        "backup": backup.status(),
    }


def _due(notice) -> date | None:
    value = (notice.data or {}).get("due")
    try:
        return date.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def _rows(notices, today: date) -> list[dict]:
    """Overdue first, then by due date (none last). Overdue is decided here, against today in
    Europe/Berlin, so a stored snapshot does not keep yesterday's view of "due"."""
    rows = []
    for notice in notices:
        due = _due(notice)
        rows.append({"notice": notice, "due": due, "overdue": bool(due and due < today)})
    rows.sort(key=lambda r: (not r["overdue"], r["due"] or date.max, r["notice"].title))
    return rows


def kigis(user, limit: int = 6) -> dict:
    """The KiGis tile (ADR 0046): open outgoing invoices and the person's open KiGis tasks,
    as last read by the board watches. Read only; nothing here calls KiGis."""
    today = timezone.localdate()
    watches = {w.source: w for w in WATCHES if w.connection == "kigis"}
    invoices = _rows(board_notices(user, "kigis-invoices"), today)
    tasks = _rows(board_notices(user, "kigis-tasks"), today)
    open_sum = sum(
        (Decimal(r["notice"].data.get("open_amount") or 0) for r in invoices), Decimal("0")
    )
    overdue_sum = sum(
        (Decimal(r["notice"].data.get("open_amount") or 0) for r in invoices if r["overdue"]),
        Decimal("0"),
    )
    seen = [r["notice"].last_seen_at for r in (*invoices, *tasks)]
    return {
        "configured": any(watch_ready(w) for w in watches.values()),
        "invoices": invoices[:limit],
        "invoice_count": len(invoices),
        "invoice_overdue": sum(r["overdue"] for r in invoices),
        "invoice_sum": open_sum,
        "invoice_overdue_sum": overdue_sum,
        "tasks": tasks[:limit],
        "task_count": len(tasks),
        "task_overdue": sum(r["overdue"] for r in tasks),
        "as_of": max(seen) if seen else None,
    }


def _midnight(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def _event_row(event: CalendarEvent, day: date, labels: dict) -> dict:
    """One appointment on one day. Times are shown in Europe/Berlin; an appointment that began
    the day before shows when it ends, one that goes on into the next day when it begins."""
    start, end = timezone.localtime(event.starts_at), timezone.localtime(event.ends_at)
    if event.all_day or (start.date() < day and end.date() > day):
        mode = "all_day"
    elif start.date() < day:
        mode = "until"
    elif end.date() > day and end != _midnight(day + timedelta(days=1)):
        mode = "from"
    else:
        mode = "range"
    return {
        "kind": "event",
        "order": (mode != "all_day", start),
        "event": event,
        "mode": mode,
        "start": start,
        "end": end,
        "free": event.show_as == "free",
        "source": labels.get(event.source, event.source),
    }


def _on(value, day, today) -> bool:
    return bool(value) and (value == day or (day == today and value < today))


def _todo_row(todo, day, today) -> dict | None:
    """The todo's row on ``day``: due, up for follow-up, or both (shown once)."""
    due = _on(todo.due_on, day, today)
    follow_up = _on(todo.follow_up_on, day, today)
    if not (due or follow_up):
        return None
    dates = [d for d, on in ((todo.due_on, due), (todo.follow_up_on, follow_up)) if on]
    return {
        "kind": "todo",
        "todo": todo,
        "date": min(dates),
        "due": due,
        "overdue": due and todo.due_on < today,
        "follow_up": follow_up,
        "follow_up_since": todo.follow_up_on if follow_up and todo.follow_up_on < today else None,
    }


def agenda(user, days: int = 2) -> dict:
    """The "Heute & morgen" card (ADR 0049): appointments from the calendar snapshot, the
    person's open todos due or up for follow-up on these days (overdue ones and follow-ups not
    yet dealt with under today, ADR 0054) and proposals that expire. Read only; nothing here
    calls a calendar."""
    today = timezone.localdate()
    dates = [today + timedelta(days=n) for n in range(days)]
    start, end = _midnight(today), _midnight(today + timedelta(days=days))
    events = list(
        CalendarEvent.objects.filter(on_behalf_of=user, starts_at__lt=end, ends_at__gt=start)
    )
    todos = list(
        Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN)
        .filter(Q(due_on__lte=dates[-1]) | Q(follow_up_on__lte=dates[-1]))
        .order_by("priority", "pk")
    )
    expiring = list(
        Proposal.objects.filter(
            on_behalf_of=user, status__in=Proposal.OPEN, expires_at__lt=end
        ).order_by("expires_at")
    )
    labels = calendar.labels()
    result = []
    for day in dates:
        day_start, day_end = _midnight(day), _midnight(day + timedelta(days=1))
        rows = [
            _event_row(e, day, labels)
            for e in events
            if e.starts_at < day_end
            and (e.ends_at > day_start or (e.ends_at == e.starts_at == day_start))
        ]
        rows.sort(key=lambda r: r["order"])
        day_todos = [row for row in (_todo_row(t, day, today) for t in todos) if row]
        day_todos.sort(key=lambda r: (r["date"], r["todo"].priority, r["todo"].pk))
        day_proposals = [
            {"kind": "proposal", "proposal": p}
            for p in expiring
            if timezone.localtime(p.expires_at).date() == day
            or (day == today and p.expires_at < day_start)
        ]
        result.append(
            {
                "date": day,
                "today": day == today,
                "events": rows,
                "todos": day_todos,
                "proposals": day_proposals,
                "empty": not (rows or day_todos or day_proposals),
            }
        )
    seen = [e.last_seen_at for e in events]
    return {
        "days": result,
        "calendars": bool(list(calendar.sources())),
        "as_of": max(seen) if seen else None,
    }
