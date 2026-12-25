"""Read-only figures for the dashboard (ADR 0027). Nothing here changes state."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from jeeves.agents.models import AgentRun
from jeeves.ai import budget, gateway
from jeeves.approvals.models import Proposal
from jeeves.connections.health import overview

from . import backup, calendar, follow_ups, freshness, health
from .models import Autonomy, CalendarEvent, Notice, SourceSync, Task, Todo
from .notices import (
    WATCHES,
    board_notices,
    currency_code,
    currency_label,
    open_notices,
    watch_ready,
)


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
    done_today = (
        tasks.filter(status=Task.Status.DONE, finished_at__gte=_today_start())
        .exclude(kind=Task.Kind.CHAT)
        .count()
    )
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
        "health": health.overview(),
    }


def ai_costs() -> dict:
    """The home page's cost card: booked costs of today and this month against the monthly
    budget, read from the ledger only. ``left`` also takes off what is reserved, like the
    control room; ``percent`` may exceed 100, ``bar`` is the same capped for the bar."""
    limit, month = budget.monthly_budget(), budget.booked_month()
    held = budget.reserved_total(month=budget.periods()[0])
    used = month + held
    percent = int(used * 100 / limit) if limit > 0 else 100
    return {
        "today": budget.booked_day(),
        "month": month,
        "held": held,
        "budget": limit,
        "left": max(limit - used, Decimal("0")),
        "percent": percent,
        "bar": min(percent, 100),
        "warn": percent >= settings.JEEVES_HEALTH_BUDGET_WARN_PERCENT,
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


def _open_amount(notice) -> Decimal:
    """The amount still to be paid (partial payments already taken off by KiGis), 0 if none."""
    try:
        amount = Decimal(str((notice.data or {}).get("open_amount") or 0))
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return amount if amount.is_finite() else Decimal("0")


def invoice_totals(rows: list[dict]) -> list[dict]:
    """Open and overdue amounts per currency (ADR 0112), never added across currencies.

    One group per normalized code, EUR first, then by code; invoices without a currency form
    their own group (``currency == ""``), last, so the tile can flag them. Nothing is
    converted. Each group keeps its invoice counts.
    """
    groups: dict[str, dict] = {}
    for row in rows:
        code = currency_code((row["notice"].data or {}).get("currency"))
        group = groups.setdefault(
            code,
            {
                "currency": code,
                "label": currency_label(code),
                "count": 0,
                "sum": Decimal("0"),
                "overdue_count": 0,
                "overdue_sum": Decimal("0"),
            },
        )
        amount = _open_amount(row["notice"])
        group["count"] += 1
        group["sum"] += amount
        if row["overdue"]:
            group["overdue_count"] += 1
            group["overdue_sum"] += amount
    return sorted(
        groups.values(), key=lambda g: (not g["currency"], g["currency"] != "EUR", g["currency"])
    )


def watch_freshness(watches, ready) -> list[dict]:
    """Include a disabled watch while its last snapshot may still be visible."""
    return freshness.statuses(
        SourceSync.Kind.WATCH, {w.source: w.label for w in watches}, ready=ready
    )


def calendar_freshness() -> list[dict]:
    return freshness.statuses(
        SourceSync.Kind.CALENDAR,
        {calendar.freshness_key(s): calendar.freshness_label(s) for s in calendar.sources()},
    )


KIGIS_BOARD_SOURCES = ("kigis-invoices", "kigis-tasks")


def kigis(user, limit: int = 6) -> dict:
    """The KiGis tile (ADR 0046): open outgoing invoices and the person's open KiGis tasks,
    as last read by the board watches. Read only; nothing here calls KiGis."""
    today = timezone.localdate()
    watches = {w.source: w for w in WATCHES if w.connection == "kigis"}
    invoices = _rows(board_notices(user, "kigis-invoices"), today)
    tasks = _rows(board_notices(user, "kigis-tasks"), today)
    totals = invoice_totals(invoices)
    ready = {w.source for w in watches.values() if watch_ready(w)}
    return {
        "configured": bool(ready),
        "invoices": invoices[:limit],
        "invoice_count": len(invoices),
        "invoice_overdue": sum(r["overdue"] for r in invoices),
        "invoice_totals": totals,
        "invoice_overdue_totals": [t for t in totals if t["overdue_count"]],
        "invoice_currency_missing": sum(t["count"] for t in totals if not t["currency"]),
        "tasks": tasks[:limit],
        "task_count": len(tasks),
        "task_overdue": sum(r["overdue"] for r in tasks),
        "freshness": watch_freshness([watches[key] for key in KIGIS_BOARD_SOURCES], ready),
    }


# Agira item statuses in the order the tile lists them: what moves first, the pile last.
AGIRA_STATUS_ORDER = (
    ("Working", _("In Arbeit")),
    ("Review", _("Klärung")),
    ("Integrated", _("Integriert")),
    ("ReadyForRelease", _("Bereit für Release")),
    ("Testing", _("Umgesetzt")),
    ("Backlog", _("Backlog")),
    ("Inbox", _("Inbox")),
)
AGIRA_STATUS_RANK = {status: rank for rank, (status, _label) in enumerate(AGIRA_STATUS_ORDER)}
AGIRA_STATUS_LABELS = dict(AGIRA_STATUS_ORDER)
# Statuses the tile lists: something is moving, or it just arrived and wants triage. The rest
# (Implemented, Backlog) is only counted.
AGIRA_ACTIVE_STATUSES = ("Working", "Review", "Integrated", "ReadyForRelease", "Inbox")
AGIRA_BOARD_SOURCES = ("agira-jobs", "agira-items", "agira-closed")


def _when(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if timezone.is_aware(moment) else None


def _agira_job_row(notice) -> dict:
    data = notice.data or {}
    return {
        "notice": notice,
        "running": data.get("column") == "running",
        "waiting_limit": data.get("status") == "waiting_limit",
        "blocked": data.get("status") == "blocked",
        "long_running": bool(data.get("long_running")),
        "since": _when(data.get("started_at")) or _when(data.get("created_at")),
        "limit_reset_at": _when(data.get("limit_reset_at")),
    }


def _agira_item_row(notice) -> dict:
    data = notice.data or {}
    status = data.get("status", "")
    return {
        "notice": notice,
        "status": status,
        "status_label": AGIRA_STATUS_LABELS.get(status, notice.reason or status),
        "updated_at": _when(data.get("updated_at")),
        "closed_at": _when(data.get("closed_at")),
    }


def agira(user, limit: int = 8, closed_limit: int = 5) -> dict:
    """The Agira tile (ADR 0053): Agent Queue jobs that are running or queued, open issues by
    status and the issues closed in the last days, as last read by the board watches. Read
    only; nothing here calls Agira. Jobs that wait for a human stay under "Braucht dich" and are
    only counted here."""
    # Only the tile's own watches decide whether it is set up; ``agira-queue`` is a "Braucht
    # dich" watch and being ready says nothing about the tile's tools.
    watches = [w for w in WATCHES if w.source in AGIRA_BOARD_SOURCES]
    ready = {w.source for w in watches if watch_ready(w)}
    missing = sorted({w.tool for w in watches if w.source not in ready})
    jobs = [_agira_job_row(n) for n in board_notices(user, "agira-jobs")]
    jobs.sort(key=lambda r: (not r["running"], r["since"] or timezone.now(), r["notice"].key))
    items = [_agira_item_row(n) for n in board_notices(user, "agira-items")]
    epoch = timezone.make_aware(datetime(1970, 1, 1), timezone.get_current_timezone())
    items.sort(
        key=lambda r: (
            AGIRA_STATUS_RANK.get(r["status"], len(AGIRA_STATUS_ORDER)),
            -(r["updated_at"] or epoch).timestamp(),
        )
    )
    counts = {status: 0 for status, _label in AGIRA_STATUS_ORDER}
    for row in items:
        if row["status"] in counts:
            counts[row["status"]] += 1
    closed = [_agira_item_row(n) for n in board_notices(user, "agira-closed")]
    closed.sort(key=lambda r: r["closed_at"] or epoch, reverse=True)
    attention = Notice.objects.filter(
        on_behalf_of=user,
        source="agira-queue",
        resolved_at__isnull=True,
        dismissed_at__isnull=True,
    ).count()
    return {
        "configured": not missing,
        "missing_tools": missing,
        "jobs": jobs,
        "running_count": sum(r["running"] for r in jobs),
        "queued_count": sum(not r["running"] for r in jobs),
        "attention": attention,
        "items": [r for r in items if r["status"] in AGIRA_ACTIVE_STATUSES][:limit],
        "item_count": len(items),
        "active_count": sum(counts[s] for s in AGIRA_ACTIVE_STATUSES),
        "status_counts": [
            {"status": status, "label": label, "count": counts[status]}
            for status, label in AGIRA_STATUS_ORDER
            if counts[status]
        ],
        "closed": closed[:closed_limit],
        "closed_count": len(closed),
        "freshness": watch_freshness(watches, ready),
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
    yet dealt with under today, ADR 0055), sent mails still without an answer (ADR 0079) and
    proposals that expire. Read only; nothing here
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
        day_follow_ups = follow_ups.agenda_rows(day, today)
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
                "follow_ups": day_follow_ups,
                "proposals": day_proposals,
                "empty": not (rows or day_todos or day_follow_ups or day_proposals),
            }
        )
    sources = calendar_freshness()
    return {
        "days": result,
        "calendars": bool(sources),
        "freshness": sources,
    }
