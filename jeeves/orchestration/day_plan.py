"""The day plan: open todos fitted into real free time (ADR 0121).

Built by code from local snapshots only: appointments from ``CalendarEvent`` (ADR 0049; a
page view never calls a calendar and Jeeves never writes to one), the person's todos and the
working hours in ``DayPlanSettings``. No model call.

How a plan is made:

1. **Busy time.** Appointments shown as busy, tentative, out of office or unknown block their
   time, widened by the buffer on both sides; overlapping blocks from all calendars are merged.
   An all-day appointment blocks the day only when it is shown as busy or out of office (Graph
   marks birthdays and holidays as free). Blocks the person pinned are busy time as well.
2. **Free time** is the working hours of the day minus busy time, today only from now on.
   Everything is computed with aware datetimes, so a day with a daylight saving change is as
   long as it really is.
3. **Order of work:** a todo that carries an open promise of the person's (ADR 0119) first,
   then by due date (overdue first, no date last), then by priority. Blocked todos, todos
   without an estimate and todos that may not start yet are listed, never planned.
4. **Fitting:** each todo goes into the first free gap that holds it whole, focus periods
   first. Only a todo the person marked as splittable may be spread over several gaps, each
   piece at least ``min_chunk_minutes``. What does not fit is listed with the reason.
5. **Priorities:** up to three, pinned blocks first. A pinned block is the person's choice
   and survives every recalculation; only the person moves or removes it.
6. **Stale availability:** when a calendar was not read completely in time (ADR 0113) or no
   calendar is set up, the plan shows priorities with a warning and no times.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from jeeves.audit import service as audit

from . import dashboard
from .models import CalendarEvent, Commitment, DayPlanPin, DayPlanSettings, Todo

PRIORITIES = 3
# Appointments that leave the time free.
FREE = {"free", "workingelsewhere"}
# All-day appointments that block the whole day.
ALL_DAY_BUSY = {"busy", "oof"}
_PERIOD = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")


class DayPlanError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, order=True)
class Interval:
    start: datetime
    end: datetime

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


@dataclass
class Candidate:
    """One todo the plan considers. ``key`` orders the work; ``reasons`` explain the order."""

    todo: Todo
    key: tuple
    reasons: list[str]
    commitment: Commitment | None = None


@dataclass
class Placed:
    candidate: Candidate
    blocks: list[Interval]
    focus: bool = False
    pinned: bool = False
    conflict: bool = False


@dataclass
class Plan:
    day: date
    stale: bool
    no_calendar: bool
    working: bool
    placed: list[Placed] = field(default_factory=list)
    unfit: list[tuple[Candidate, str]] = field(default_factory=list)
    blocked: list[Candidate] = field(default_factory=list)
    unestimated: list[Candidate] = field(default_factory=list)
    later: int = 0
    free_minutes: int = 0
    priorities: list[dict] = field(default_factory=list)
    freshness: list[dict] = field(default_factory=list)

    @property
    def overloaded(self) -> bool:
        return any(reason == "no_time" for _c, reason in self.unfit)


# --- Settings ------------------------------------------------------------------------------


def settings_for(user) -> DayPlanSettings:
    row = DayPlanSettings.objects.filter(on_behalf_of=user).first()
    return row or DayPlanSettings(on_behalf_of=user)


def parse_periods(text: str) -> list[tuple[time, time]]:
    """``"09:00-11:00, 14:00-15:30"`` as pairs of times. Raises ``ValueError`` on anything
    else, so a form shows the mistake instead of the plan ignoring it."""
    periods = []
    for part in filter(None, (p.strip() for p in (text or "").replace(";", ",").split(","))):
        match = _PERIOD.match(part)
        if not match:
            raise ValueError(part)
        h1, m1, h2, m2 = (int(g) for g in match.groups())
        start, end = time(h1, m1), time(h2, m2)
        if end <= start:
            raise ValueError(part)
        periods.append((start, end))
    return periods


def save_settings(user, data: dict) -> DayPlanSettings:
    row = settings_for(user)
    for name in (
        "work_start",
        "work_end",
        "workdays",
        "buffer_minutes",
        "focus_periods",
        "min_chunk_minutes",
    ):
        if name in data:
            setattr(row, name, data[name])
    row.save()
    audit.record(
        action="orchestration.day_plan_settings_saved",
        on_behalf_of=user,
        actor_user=user,
        object_urn=f"jeeves:day_plan_settings:{row.pk}",
    )
    return row


# --- Pure planning -------------------------------------------------------------------------


def _at(day: date, value: time) -> datetime:
    """Local wall time on ``day`` (Europe/Berlin), in UTC. Python subtracts two datetimes of
    the same zone by wall clock, so all arithmetic here runs in UTC: a day with a daylight
    saving change is then as long as it really is."""
    local = timezone.make_aware(datetime.combine(day, value), timezone.get_current_timezone())
    return local.astimezone(UTC)


def _midnight(day: date) -> datetime:
    return _at(day, time.min)


def merge(intervals) -> list[Interval]:
    """Overlapping or touching intervals as one."""
    merged: list[Interval] = []
    for item in sorted(i for i in intervals if i.end > i.start):
        if merged and item.start <= merged[-1].end:
            if item.end > merged[-1].end:
                merged[-1] = Interval(merged[-1].start, item.end)
        else:
            merged.append(item)
    return merged


def busy_intervals(events, day: date, buffer: timedelta) -> list[Interval]:
    """The busy time of ``day`` from appointments of all calendars, merged."""
    day_start, day_end = _midnight(day), _midnight(day + timedelta(days=1))
    blocks = []
    for event in events:
        show_as = (event.show_as or "").lower()
        if event.all_day:
            if show_as in ALL_DAY_BUSY and event.starts_at < day_end and event.ends_at > day_start:
                blocks.append(Interval(day_start, day_end))
            elif show_as in ALL_DAY_BUSY and event.starts_at == event.ends_at == day_start:
                blocks.append(Interval(day_start, day_end))
            continue
        if show_as in FREE:
            continue
        blocks.append(Interval(event.starts_at - buffer, event.ends_at + buffer))
    return merge(blocks)


def subtract(windows, busy) -> list[Interval]:
    """``windows`` without ``busy``; both sorted, ``busy`` merged."""
    gaps = []
    for window in windows:
        cursor = window.start
        for block in busy:
            if block.end <= cursor or block.start >= window.end:
                continue
            if block.start > cursor:
                gaps.append(Interval(cursor, block.start))
            cursor = max(cursor, block.end)
        if cursor < window.end:
            gaps.append(Interval(cursor, window.end))
    return gaps


def _split_by_focus(gaps, focus) -> list[tuple[Interval, bool]]:
    """Each gap cut at focus period edges, each piece marked as focus time or not."""
    pieces = []
    for gap in gaps:
        inside = subtract([gap], [f for f in focus])
        focus_parts = subtract([gap], merge(inside))
        pieces += [(p, True) for p in focus_parts] + [(p, False) for p in inside]
    # Focus time first, then by time of day.
    return sorted(pieces, key=lambda p: (not p[1], p[0].start))


def _consume(pieces, index: int, block: Interval, buffer: timedelta) -> None:
    """Take ``block`` (plus buffer) out of piece ``index``; time before and after stays free."""
    piece, in_focus = pieces[index]
    before = Interval(piece.start, block.start - buffer)
    after = Interval(block.end + buffer, piece.end)
    pieces[index] = (after, in_focus)
    if before.end > before.start:
        pieces.append((before, in_focus))


def fit(
    candidates, gaps, *, focus=(), buffer=timedelta(0), min_chunk=timedelta(minutes=30)
) -> tuple[list[Placed], list[tuple[Candidate, str]]]:
    """Fit ``candidates`` (already in order) into ``gaps``. Pure.

    A todo takes the first gap, focus time first, that holds its whole estimate. Only a
    splittable todo is spread over several gaps, and only in pieces of at least ``min_chunk``;
    if the gaps cannot hold it whole it is not planned at all."""
    pieces = _split_by_focus(sorted(gaps), merge(focus))
    placed, unfit = [], []
    for candidate in candidates:
        todo = candidate.todo
        need = timedelta(minutes=todo.estimate_minutes)
        earliest = todo.not_before
        usable = []
        for index, (piece, in_focus) in enumerate(pieces):
            start = max(piece.start, earliest) if earliest else piece.start
            if piece.end > start:
                usable.append((index, Interval(start, piece.end), in_focus))
        whole = next((u for u in usable if u[1].end - u[1].start >= need), None)
        if whole is not None:
            index, piece, in_focus = whole
            block = Interval(piece.start, piece.start + need)
            _consume(pieces, index, block, buffer)
            placed.append(Placed(candidate, [block], focus=in_focus))
        elif todo.splittable:
            blocks, left = [], need
            for index, piece, _in_focus in usable:
                if left <= timedelta(0):
                    break
                length = piece.end - piece.start
                if length < min_chunk:
                    continue
                take = min(left, length)
                rest = left - take
                if timedelta(0) < rest < min_chunk:
                    # Never leave a remainder smaller than one piece.
                    take = left - min_chunk
                    if take < min_chunk:
                        continue
                blocks.append((index, Interval(piece.start, piece.start + take)))
                left -= take
            if left > timedelta(0):
                unfit.append((candidate, "no_time"))
                continue
            for index, block in sorted(blocks, key=lambda b: -b[0]):
                _consume(pieces, index, block, buffer)
            placed.append(Placed(candidate, sorted(b for _i, b in blocks)))
        else:
            total = sum((u[1].end - u[1].start for u in usable), timedelta(0))
            unfit.append((candidate, "no_gap" if total >= need else "no_time"))
            continue
        pieces = [p for p in pieces if p[0].end > p[0].start]
        pieces.sort(key=lambda p: (not p[1], p[0].start))
    return placed, unfit


# --- Reading the snapshots -----------------------------------------------------------------


def _commitments(user) -> dict[int, Commitment]:
    """Open promises of the person's own (``mine``), by todo."""
    rows = Commitment.objects.filter(
        on_behalf_of=user,
        direction=Commitment.Direction.MINE,
        status__in=Commitment.OPEN,
        todo__isnull=False,
    ).order_by(Commitment._meta.ordering[0])
    found: dict[int, Commitment] = {}
    for row in rows:
        found.setdefault(row.todo_id, row)
    return found


def candidate(todo: Todo, day: date, commitment: Commitment | None) -> Candidate:
    reasons = []
    if commitment is not None:
        text = _("Zusage an %(who)s") % {"who": commitment.counterparty}
        if commitment.due_on:
            text += " " + _("bis %(d)s") % {"d": f"{commitment.due_on:%d.%m.}"}
        reasons.append(text)
    if todo.due_on and todo.due_on < day:
        reasons.append(_("überfällig seit %(d)s") % {"d": f"{todo.due_on:%d.%m.}"})
    elif todo.due_on == day:
        reasons.append(_("fällig heute") if day == timezone.localdate() else _("fällig an dem Tag"))
    elif todo.due_on:
        reasons.append(_("fällig am %(d)s") % {"d": f"{todo.due_on:%d.%m.}"})
    if todo.priority <= 2:
        reasons.append(_("Priorität: %(p)s") % {"p": todo.get_priority_display()})
    if not reasons:
        reasons.append(_("nichts drängt, aber Zeit ist frei"))
    promised = commitment.due_on if commitment and commitment.due_on else date.max
    key = (
        commitment is None,
        promised,
        todo.due_on or date.max,
        todo.priority,
        todo.pk,
    )
    return Candidate(todo, key, reasons, commitment)


def _events(user, day: date):
    start, end = _midnight(day), _midnight(day + timedelta(days=1))
    return CalendarEvent.objects.filter(on_behalf_of=user, starts_at__lte=end, ends_at__gte=start)


def unfit_text(reason: str, todo: Todo) -> str:
    if reason == "no_gap":
        return _("Keine freie Lücke von %(n)d Minuten am Stück") % {"n": todo.estimate_minutes}
    return _("Nicht genug freie Zeit an diesem Tag")


def build(user, day: date | None = None, *, now: datetime | None = None) -> Plan:
    """The plan of ``day`` (default today). Read only: nothing is stored and nothing called."""
    today = timezone.localdate()
    day = day or today
    now = now or timezone.now()
    config = settings_for(user)
    buffer = timedelta(minutes=config.buffer_minutes)
    freshness = dashboard.calendar_freshness()
    no_calendar = not freshness
    stale = no_calendar or any(row["state"] != "fresh" for row in freshness)
    working = str(day.isoweekday()) in (config.workdays or "")
    plan = Plan(day=day, stale=stale, no_calendar=no_calendar, working=working)
    plan.freshness = freshness

    commitments = _commitments(user)
    day_end = _midnight(day + timedelta(days=1))
    todos = list(
        Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN).order_by("priority", "pk")
    )
    pins = {
        p.todo_id: p for p in DayPlanPin.objects.filter(on_behalf_of=user, day=day, todo__in=todos)
    }
    candidates = []
    for todo in todos:
        if todo.pk in pins:
            continue
        if (todo.not_before and todo.not_before >= day_end) or (
            todo.follow_up_on and todo.follow_up_on > day
        ):
            plan.later += 1
            continue
        item = candidate(todo, day, commitments.get(todo.pk))
        if todo.blocked_by.strip():
            plan.blocked.append(item)
        elif not todo.estimate_minutes:
            plan.unestimated.append(item)
        else:
            candidates.append(item)
    candidates.sort(key=lambda c: c.key)
    plan.unestimated.sort(key=lambda c: c.key)
    plan.blocked.sort(key=lambda c: c.key)

    busy = busy_intervals(list(_events(user, day)), day, buffer)
    pinned = []
    for pin in sorted(pins.values(), key=lambda p: p.starts_at):
        item = candidate(pin.todo, day, commitments.get(pin.todo_id))
        block = Interval(pin.starts_at.astimezone(UTC), pin.ends_at.astimezone(UTC))
        conflict = any(b.start < block.end - buffer and b.end > block.start + buffer for b in busy)
        pinned.append(Placed(item, [block], pinned=True, conflict=conflict))
    if not stale and working:
        windows = [Interval(_at(day, config.work_start), _at(day, config.work_end))]
        if day == today:
            start = max(now, windows[0].start)
            start += timedelta(minutes=-start.minute % 5, seconds=-start.second)
            start = start.replace(microsecond=0)
            windows = [Interval(start, windows[0].end)] if start < windows[0].end else []
        pin_busy = [Interval(p.blocks[0].start - buffer, p.blocks[0].end + buffer) for p in pinned]
        gaps = subtract(windows, merge(busy + pin_busy))
        plan.free_minutes = sum(g.minutes for g in gaps)
        focus = [Interval(_at(day, a), _at(day, b)) for a, b in _periods(config)]
        plan.placed, plan.unfit = fit(
            candidates,
            gaps,
            focus=focus,
            buffer=buffer,
            min_chunk=timedelta(minutes=max(config.min_chunk_minutes, 5)),
        )
    plan.placed = pinned + plan.placed
    plan.priorities = _priorities(plan, candidates, pinned)
    return plan


def _periods(config: DayPlanSettings) -> list[tuple[time, time]]:
    try:
        return parse_periods(config.focus_periods)
    except ValueError:
        return []


def _priorities(plan: Plan, candidates, pinned) -> list[dict]:
    """Up to three: the pinned blocks first, then the first planned todos (or, without
    reliable availability, the first todos in order, without times)."""
    rows = [{"placed": p, "candidate": p.candidate, "blocks": p.blocks} for p in pinned]
    if plan.stale or not plan.working:
        rest = [{"placed": None, "candidate": c, "blocks": []} for c in candidates]
        rest += [{"placed": None, "candidate": c, "blocks": []} for c in plan.unestimated]
        rest.sort(key=lambda r: r["candidate"].key)
    else:
        rest = [
            {"placed": p, "candidate": p.candidate, "blocks": p.blocks}
            for p in sorted(plan.placed, key=lambda p: p.candidate.key)
            if not p.pinned
        ]
    return (rows + rest)[:PRIORITIES]


# --- The person's choices ------------------------------------------------------------------


def pin(user, todo: Todo, day: date, start: time, end: time) -> DayPlanPin:
    """Fix a block for ``todo`` on ``day`` (create or move). Only the person calls this."""
    starts_at, ends_at = _at(day, start), _at(day, end)
    if ends_at <= starts_at:
        raise DayPlanError("The block ends before it starts.", reason="order")
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        if todo.on_behalf_of_id != user.pk or todo.status != Todo.Status.OPEN:
            raise DayPlanError("The todo is not open.", reason="not_open")
        row, _created = DayPlanPin.objects.update_or_create(
            day=day,
            todo=todo,
            defaults={"starts_at": starts_at, "ends_at": ends_at, "on_behalf_of": user},
        )
        audit.record(
            action="orchestration.day_plan_pinned",
            on_behalf_of=user,
            actor_user=user,
            object_urn=todo.urn,
            details={"day": day.isoformat(), "start": f"{start:%H:%M}", "end": f"{end:%H:%M}"},
        )
    return row


def unpin(user, todo: Todo, day: date) -> bool:
    deleted, _rows = DayPlanPin.objects.filter(on_behalf_of=user, todo=todo, day=day).delete()
    if deleted:
        audit.record(
            action="orchestration.day_plan_unpinned",
            on_behalf_of=user,
            actor_user=user,
            object_urn=todo.urn,
            details={"day": day.isoformat()},
        )
    return bool(deleted)


def briefing_rows(user, day: date) -> list[dict]:
    """The priorities for the morning briefing: title and, with fresh availability, the time."""
    plan = build(user, day)
    rows = []
    for row in plan.priorities:
        blocks = row["blocks"]
        rows.append(
            {
                "title": row["candidate"].todo.title,
                "todo": row["candidate"].todo.pk,
                "time": (
                    ", ".join(
                        f"{timezone.localtime(b.start):%H:%M}–{timezone.localtime(b.end):%H:%M}"
                        for b in blocks
                    )
                    if blocks and (not plan.stale or row["placed"] and row["placed"].pinned)
                    else ""
                ),
                "why": "; ".join(row["candidate"].reasons),
            }
        )
    return rows
