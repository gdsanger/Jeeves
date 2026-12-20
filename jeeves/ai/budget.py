"""Budget ledger of the AI gateway: periods, reservations, settlement, alerts (ADR 0114).

Two modes, ``JEEVES_AI_BUDGET_MODE``:

* ``observe`` (default): exactly the guard of ADR 0016. A call is refused when the booked
  costs of the month already reach the budget. No reservation is written.
* ``strict``: before the provider is reached, a call *reserves* a conservative upper bound.
  The check and the insert of the reservation run in one short transaction behind a PostgreSQL
  advisory lock, so two workers can never spend the same remaining budget. The lock lives only
  inside that transaction: it is gone before the network call starts. Strict mode therefore
  must not be entered from inside a caller's own transaction.

Period ownership: a reservation, and every ``AiCall`` booked for it, belong to the Berlin month
and day in which the reservation was made, however late it settles. Nothing is counted twice
(a settled reservation stops counting as reserved in the same transaction that books its
calls) and nothing is lost over midnight.

Only metadata is stored here: no prompts, no results.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import AiCall, BudgetAlert, BudgetReservation

OBSERVE = "observe"
STRICT = "strict"

# Percent of the monthly budget at which one alert is persisted per month.
ALERT_THRESHOLDS = (75, 90, 100)

# Arbitrary constant key of the advisory lock that serializes reservations.
_LOCK_KEY = 1140114
_BERLIN = ZoneInfo("Europe/Berlin")
_job = ContextVar("ai_budget_job", default=None)


@contextmanager
def job_scope(task_urn: str, *, background: bool):
    """Use one budget across an agent's decisions and its child skill runs."""
    token = _job.set((task_urn, background))
    try:
        yield
    finally:
        _job.reset(token)


HELD = (BudgetReservation.State.ACTIVE, BudgetReservation.State.UNCERTAIN)
_ZERO = Decimal(0)
_EUR = Decimal("0.000001")

# The provider was provably never reached, or rejected the request before doing any work.
_NEVER_REACHED = frozenset({"not_configured", "unknown_provider", "unsupported"})


class Refusal(Exception):
    """A reservation was refused. ``error_type`` names the limit; it is safe to book and show."""

    def __init__(self, error_type: str):
        super().__init__(error_type)
        self.error_type = error_type


def mode() -> str:
    value = settings.JEEVES_AI_BUDGET_MODE
    if value not in (STRICT, OBSERVE):
        raise ValueError("JEEVES_AI_BUDGET_MODE must be observe or strict")
    return value


def is_strict() -> bool:
    return mode() == STRICT


def _money(name: str) -> Decimal:
    return Decimal(str(getattr(settings, name, "0") or "0"))


def monthly_budget() -> Decimal:
    return Decimal(settings.JEEVES_AI_MONTHLY_BUDGET_EUR)


# --- periods ---------------------------------------------------------------------------------


def periods(now=None) -> tuple[date, date]:
    """(first day of the month, day) in Europe/Berlin."""
    day = timezone.localtime(now or timezone.now(), _BERLIN).date()
    return day.replace(day=1), day


def _aware(day: date):
    return timezone.make_aware(timezone.datetime(day.year, day.month, day.day), _BERLIN)


def _next_month(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def booked_month(month: date | None = None) -> Decimal:
    """Booked costs owned by a month. Rows from before ADR 0114 count by their time stamp."""
    month = month or periods()[0]
    legacy = Q(
        period_month__isnull=True,
        created_at__gte=_aware(month),
        created_at__lt=_aware(_next_month(month)),
    )
    total = AiCall.objects.filter(Q(period_month=month) | legacy).aggregate(s=Sum("cost_eur"))["s"]
    return total or _ZERO


def booked_day(day: date | None = None) -> Decimal:
    day = day or periods()[1]
    legacy = Q(
        period_day__isnull=True,
        created_at__gte=_aware(day),
        created_at__lt=_aware(day + timedelta(days=1)),
    )
    total = AiCall.objects.filter(Q(period_day=day) | legacy).aggregate(s=Sum("cost_eur"))["s"]
    return total or _ZERO


def reserved_total(
    *, month: date | None = None, day: date | None = None, run_urn: str = ""
) -> Decimal:
    """Upper bounds currently held (active and uncertain reservations)."""
    rows = BudgetReservation.objects.filter(state__in=HELD)
    if month:
        rows = rows.filter(period_month=month)
    if day:
        rows = rows.filter(period_day=day)
    if run_urn:
        rows = rows.filter(run_urn=run_urn)
    return rows.aggregate(s=Sum("reserved_eur"))["s"] or _ZERO


# --- reserve ---------------------------------------------------------------------------------


def lock_ledger() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_KEY])


def stale_before():
    """Reservations active since before this moment belong to a worker that is gone: no job
    runs longer than ``JEEVES_AI_RESERVATION_STALE_MINUTES`` (more than the task timeout)."""
    return timezone.now() - timedelta(minutes=int(settings.JEEVES_AI_RESERVATION_STALE_MINUTES))


def sweep_stale() -> int:
    """Turn the reservations of lost workers into ``uncertain``. They count the same as before;
    the new state makes them visible and open to reconciliation."""
    return BudgetReservation.objects.filter(
        state=BudgetReservation.State.ACTIVE, created_at__lt=stale_before()
    ).update(state=BudgetReservation.State.UNCERTAIN, error_type="worker_lost")


def reserve(
    *, choice, kind: str, skill: str, run_urn, bound: Decimal, estimate: Decimal, priority: str
) -> BudgetReservation:
    """Check every limit against booked costs plus held reservations and hold ``bound``.

    Raises ``Refusal``. One short transaction; nothing is locked once it returns.
    """
    bound = Decimal(bound).quantize(_EUR, rounding=ROUND_CEILING)
    if not bound.is_finite() or bound < 0:
        raise Refusal("invalid_bound")
    job = _job.get()
    if job:
        priority = (
            BudgetReservation.Priority.BACKGROUND
            if job[1]
            else BudgetReservation.Priority.INTERACTIVE
        )
    run = str(run_urn) if run_urn else ""
    with transaction.atomic(durable=True):
        lock_ledger()
        sweep_stale()
        month, day = periods()
        budget = monthly_budget()
        if booked_month(month) + reserved_total(month=month) + bound > budget:
            raise Refusal("budget_exceeded")
        daily = _money("JEEVES_AI_DAILY_BUDGET_EUR")
        if daily > 0 and booked_day(day) + reserved_total(day=day) + bound > daily:
            raise Refusal("daily_budget_exceeded")
        per_job = _money("JEEVES_AI_JOB_LIMIT_EUR")
        if per_job > 0:
            used = _ZERO
            if job:
                used = (
                    BudgetReservation.objects.filter(job_urn=job[0])
                    .exclude(state=BudgetReservation.State.RELEASED)
                    .aggregate(s=Sum(Coalesce("actual_eur", "reserved_eur")))["s"]
                    or _ZERO
                )
            elif run:
                booked = AiCall.objects.filter(run_urn=run).aggregate(s=Sum("cost_eur"))["s"]
                used = (booked or _ZERO) + reserved_total(run_urn=run)
            if used + bound > per_job:
                raise Refusal("job_limit_exceeded")
        share = int(getattr(settings, "JEEVES_AI_BACKGROUND_SHARE_PERCENT", 0) or 0)
        if share > 0 and priority == BudgetReservation.Priority.BACKGROUND:
            used = (
                BudgetReservation.objects.filter(period_month=month, priority=priority)
                .exclude(state__in=[BudgetReservation.State.RELEASED])
                .aggregate(s=Sum(Coalesce("actual_eur", "reserved_eur")))["s"]
                or _ZERO
            )
            if used + bound > budget * share / 100:
                raise Refusal("background_share_exceeded")
        return BudgetReservation.objects.create(
            priority=priority,
            job_urn=job[0] if job else "",
            period_month=month,
            period_day=day,
            kind=kind,
            provider=choice.provider,
            model=choice.model,
            skill=skill,
            run_urn=run,
            reserved_eur=bound,
            estimate_eur=Decimal(estimate).quantize(_EUR),
        )


# --- settle ----------------------------------------------------------------------------------


def _finish(reservation, book, state, error_type) -> list[AiCall]:
    """Lock the ledger before the row, just as reserve does. Otherwise a concurrent
    reserve could read booked totals before settlement and held totals after it."""
    with transaction.atomic():
        lock_ledger()
        row = BudgetReservation.objects.select_for_update().get(pk=reservation.pk)
        if row.state not in HELD:
            return list(row.calls.order_by("pk"))
        calls = book(row)
        row.actual_eur = sum((c.cost_eur for c in calls), _ZERO)
        row.state = state
        row.settled_at = timezone.now()
        row.error_type = error_type[:100]
        row.save(update_fields=["actual_eur", "state", "settled_at", "error_type"])
    return calls


def settle(reservation: BudgetReservation, book, *, error_type: str = "") -> list[AiCall]:
    return _finish(reservation, book, BudgetReservation.State.SETTLED, error_type)


def release(reservation: BudgetReservation, book, *, error_type: str = "") -> list[AiCall]:
    return _finish(reservation, book, BudgetReservation.State.RELEASED, error_type)


def uncertain_call(reservation, error_type, book):
    """Keep the hold and record at most one failed attempt, even on repeated callbacks."""
    with transaction.atomic():
        if mark_uncertain(reservation, error_type):
            return book(reservation)
        return reservation.calls.order_by("pk").first()


def mark_uncertain(reservation: BudgetReservation, error_type: str) -> bool:
    """Keep the upper bound counted: the provider may have been reached and billed.

    An atomic conditional update, safe to call from a dying worker. Returns whether it changed
    the row (a reservation that is already closed is never reopened)."""
    changed = BudgetReservation.objects.filter(
        pk=reservation.pk, state=BudgetReservation.State.ACTIVE
    ).update(state=BudgetReservation.State.UNCERTAIN, error_type=error_type[:100])
    return bool(changed)


def is_definite_failure(error_type: str) -> bool:
    """A failure after which the provider cannot have billed anything."""
    if error_type in _NEVER_REACHED:
        return True
    return error_type.startswith("http_4") and error_type != "http_408"


def reconcile(reservation: BudgetReservation, actual_eur: Decimal, *, book) -> list[AiCall]:
    """Operator path: close an uncertain reservation with the cost the provider's invoice shows.

    ``actual_eur`` of zero frees the money, a positive amount is booked as the call's cost.
    Only ``uncertain`` (and stuck ``active``) reservations can be reconciled, once."""
    actual = Decimal(actual_eur).quantize(_EUR)
    if not actual.is_finite() or actual < 0:
        raise ValueError("actual_eur must not be negative")
    with transaction.atomic():
        # A concurrent reserve must not read booked totals before this commit
        # and held totals after it. Always lock the ledger before the row.
        lock_ledger()
        row = BudgetReservation.objects.select_for_update().get(pk=reservation.pk)
        if row.state not in HELD:
            return list(row.calls.order_by("pk"))
        calls = book(row, actual)
        row.actual_eur = actual
        row.state = BudgetReservation.State.RECONCILED
        row.settled_at = timezone.now()
        row.save(update_fields=["actual_eur", "state", "settled_at"])
    return calls


# --- alerts ----------------------------------------------------------------------------------


def check_alerts(month: date | None = None) -> list[BudgetAlert]:
    """Persist one alert for every threshold the month has reached. Idempotent: the unique
    constraint on (month, threshold) holds against concurrent workers. Returns new alerts."""
    budget = monthly_budget()
    if budget <= 0:
        return []
    month = month or periods()[0]
    spent = booked_month(month)
    created = []
    for threshold in ALERT_THRESHOLDS:
        if spent * 100 < budget * threshold:
            break
        alert, new = BudgetAlert.objects.get_or_create(
            month=month,
            threshold=threshold,
            defaults={"spent_eur": spent, "budget_eur": budget},
        )
        if new:
            created.append(alert)
    return created


# --- display ---------------------------------------------------------------------------------


def overview() -> dict:
    """Figures for the control room, read from the ledger only (no provider is called)."""
    month, day = periods()
    # Judged at display time, like freshness: an active reservation of a lost worker shows as
    # uncertain even before the next reservation sweeps it.
    stale = Q(state=BudgetReservation.State.ACTIVE, created_at__lt=stale_before())
    uncertain = BudgetReservation.objects.filter(Q(state=BudgetReservation.State.UNCERTAIN) | stale)
    held = BudgetReservation.objects.filter(state=BudgetReservation.State.ACTIVE).exclude(stale)
    closed = BudgetReservation.objects.filter(
        period_month=month,
        state__in=[BudgetReservation.State.SETTLED, BudgetReservation.State.RECONCILED],
    )
    if is_strict():
        sums = closed.aggregate(
            estimate=Sum("estimate_eur"), actual=Sum("actual_eur"), n=Count("pk")
        )
    else:
        sums = AiCall.objects.filter(
            period_month=month,
            estimate_eur__isnull=False,
            reservation__isnull=True,
            status__in=(AiCall.Status.OK, AiCall.Status.REFUSED),
        ).aggregate(estimate=Sum("estimate_eur"), actual=Sum("cost_eur"), n=Count("pk"))
    return {
        "mode": mode(),
        "budget": monthly_budget(),
        "day": day,
        "booked": booked_month(month),
        "reserved": held.filter(period_month=month).aggregate(s=Sum("reserved_eur"))["s"] or _ZERO,
        "reserved_count": held.filter(period_month=month).count(),
        "uncertain": uncertain.filter(period_month=month).aggregate(s=Sum("reserved_eur"))["s"]
        or _ZERO,
        "uncertain_rows": list(uncertain.order_by("created_at")[:20]),
        "estimate": sums["estimate"] or _ZERO,
        "actual": sums["actual"] or _ZERO,
        "closed_count": sums["n"],
        "alerts": list(BudgetAlert.objects.filter(month=month)),
    }
