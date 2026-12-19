"""Jeeves checks itself and says when something is stuck (ADR 0081).

The only entry point for health checks. ``run`` (schedule ``jeeves:health``) asks each check
what it sees, stores one ``HealthCheck`` row per finding and raises or resolves a notice of
the internal source ``health`` ("Braucht dich"). ``overview`` reads the stored rows for the
dashboard and the control room; a page view never probes a host.

Rules:

- Code decides, from counts, timestamps, error codes and state files; no model.
- A check only looks. The one thing it does besides reading is a single short embedding call
  while chunks wait for their vectors: that is the harmless retry of what the index job does
  anyway. Nothing is restarted, reset, re-queued or raised (no limit, no budget).
- An error becomes a notice once it shows in two runs in a row, so a single network hiccup
  stays quiet; deterministic findings (limit reached, login needed, deploy failed, schedule
  missing) are raised at once. Warnings show on the dashboard only.
- Every change of state is logged (key and codes, never content) and audited.
- Whether the checks themselves still run is judged at display time from ``checked_at``: a
  dead worker cannot report itself.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django_q.models import Failure, Schedule

from jeeves.ai import gateway
from jeeves.audit import service as audit
from jeeves.connections.models import Connection, Mailbox, OAuthGrant, Tool, ToolInvocation
from jeeves.connections.tools import writes_today
from jeeves.context import service as context
from jeeves.context.models import Source, SyncState
from jeeves.core.principal import principal

from . import notices
from . import schedules as schedule_defs
from .models import HealthCheck, Notice

logger = logging.getLogger(__name__)

NOTICE_SOURCE = "health"
OK, WARN, ERROR = HealthCheck.State.OK, HealthCheck.State.WARN, HealthCheck.State.ERROR
RANK = {OK: 0, WARN: 1, ERROR: 2}

# Pages a finding points to (plain paths: orchestration does not import the web layer).
URL_CONTROL = "/leitstand/#gesundheit"
URL_CONNECTIONS = "/verbindungen/"
URL_MAIL = "/post/"
URL_CONTEXT = "/kontext/"
URL_FAILURES = "/admin/django_q/failure/"


@dataclass(frozen=True)
class Finding:
    key: str
    label: str
    state: str
    reason: str = ""
    detail: str = ""
    url: str = ""
    # Deterministic: raise the notice at once instead of after a second run.
    immediate: bool = False


def _when(value: datetime | None) -> str:
    return timezone.localtime(value).strftime("%d.%m. %H:%M") if value else ""


# --- checks -------------------------------------------------------------------------------


def check_embeddings() -> list[Finding]:
    """Chunks wait for vectors: is the embedding host answering, and does the backlog move?"""
    label = "Einbettungen (Suche)"
    pending = context.pending_embeddings()
    if not pending:
        return [Finding("embeddings", label, OK, "Alles eingebettet")]
    error = context.check_embeddings()
    waiting = f"{pending} Abschnitte sind nur per Stichwort durchsuchbar."
    if error:
        return [
            Finding(
                "embeddings",
                label,
                ERROR,
                f"Embedding-Dienst antwortet nicht ({error})",
                f"{waiting} Der Index-Lauf versucht es alle 10 Minuten erneut.",
                URL_CONTEXT,
            )
        ]
    oldest = (
        Source.objects.filter(status=Source.Status.KEYWORDS_ONLY)
        .order_by("updated_at")
        .values_list("updated_at", flat=True)
        .first()
    )
    stale = timezone.now() - timedelta(minutes=settings.JEEVES_HEALTH_EMBED_STALE_MINUTES)
    if oldest is not None and oldest < stale:
        return [
            Finding(
                "embeddings",
                label,
                WARN,
                "Nachindizierung kommt nicht hinterher",
                f"{waiting} Der älteste wartet seit {_when(oldest)}; der Dienst antwortet.",
                URL_FAILURES,
            )
        ]
    return [Finding("embeddings", label, OK, f"{pending} Abschnitte in Arbeit")]


def check_mailboxes() -> list[Finding]:
    """Every watched mailbox is read: no sync error, and a sync not long ago."""
    found = []
    stale = timezone.now() - timedelta(minutes=settings.JEEVES_HEALTH_MAIL_STALE_MINUTES)
    for mailbox in Mailbox.objects.filter(enabled=True, connection__enabled=True).order_by("pk"):
        key, label = f"mail:{mailbox.pk}", f"Mail-Abruf {mailbox.address}"
        if mailbox.sync_error:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    "Abruf schlägt fehl",
                    f"{mailbox.sync_error} (seit {_when(mailbox.sync_error_at)})",
                    URL_MAIL,
                )
            )
        elif mailbox.last_sync_at is None:
            found.append(Finding(key, label, WARN, "Noch nie abgerufen", "", URL_MAIL))
        elif mailbox.last_sync_at < stale:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    f"Kein Abruf seit {_when(mailbox.last_sync_at)}",
                    "Läuft der Worker? Der Abruf ist alle 5 Minuten geplant.",
                    URL_MAIL,
                )
            )
        else:
            found.append(Finding(key, label, OK, f"Zuletzt {_when(mailbox.last_sync_at)}"))
    return found


def check_logins() -> list[Finding]:
    """OAuth connections whose token could not be refreshed need a new login in the app."""
    found = []
    grants = OAuthGrant.objects.filter(connection__enabled=True).select_related("connection")
    for grant in grants.order_by("connection__name"):
        key, label = f"login:{grant.connection.slug}", f"Anmeldung {grant.connection.name}"
        if grant.status == OAuthGrant.Status.NEEDS_LOGIN:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    "Anmeldung abgelaufen",
                    "Unter Verbindungen neu anmelden; bis dahin scheitert jeder Aufruf.",
                    URL_CONNECTIONS,
                    immediate=True,
                )
            )
        elif grant.status == OAuthGrant.Status.ACTIVE:
            found.append(Finding(key, label, OK, "Verbunden"))
    return found


def check_write_limits() -> list[Finding]:
    """Daily write limit per connection: near is a hint, reached is a notice (ADR 0018)."""
    found = []
    for connection in Connection.objects.filter(enabled=True).order_by("name"):
        limit = connection.daily_write_limit
        used = writes_today(connection)
        if not used:
            continue  # nothing written today: not worth a row
        key, label = f"limit:{connection.slug}", f"Tageslimit {connection.name}"
        count = f"{used} von {limit} Schreibaktionen heute"
        if used >= limit:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    "Tageslimit erreicht",
                    f"{count}. Weitere Freigaben werden bis Mitternacht abgewiesen; "
                    "anheben im Admin unter Verbindungen.",
                    URL_CONNECTIONS,
                    immediate=True,
                )
            )
        elif used * 100 >= limit * settings.JEEVES_HEALTH_LIMIT_WARN_PERCENT:
            found.append(Finding(key, label, WARN, "Tageslimit fast erreicht", count))
        else:
            found.append(Finding(key, label, OK, count))
    return found


def check_budget() -> list[Finding]:
    """Monthly AI budget (ADR 0016): every model call is refused once it is spent."""
    label = "KI-Budget"
    budget = Decimal(str(settings.JEEVES_AI_MONTHLY_BUDGET_EUR))
    spent = gateway.month_to_date_eur()
    count = f"{spent:.2f} € von {budget:.2f} € in diesem Monat"
    if budget and spent >= budget:
        return [
            Finding(
                "budget",
                label,
                ERROR,
                "Monatsbudget aufgebraucht",
                f"{count}. Skills laufen erst im nächsten Monat wieder.",
                immediate=True,
            )
        ]
    if budget and spent * 100 >= budget * settings.JEEVES_HEALTH_BUDGET_WARN_PERCENT:
        return [Finding("budget", label, WARN, "Monatsbudget fast aufgebraucht", count)]
    return [Finding("budget", label, OK, count)]


def check_sources() -> list[Finding]:
    """Synced sources (Outline, GitHub): the last sync left no error."""
    found = []
    for state in SyncState.objects.select_related("connection").filter(connection__enabled=True):
        key, label = f"sync:{state.connection.slug}", f"Abgleich {state.connection.name}"
        if state.error_type:
            found.append(Finding(key, label, WARN, f"Abgleich fehlgeschlagen ({state.error_type})"))
        else:
            found.append(Finding(key, label, OK, f"Zuletzt {_when(state.last_sync_at)}"))
    return found


def check_watches() -> list[Finding]:
    """Notice watches (ADR 0036) that would silently do nothing.

    ``notices.poll_watch`` skips a watch whose connection or read tool it cannot find and only
    logs a failed call: right for a source that is simply not set up, but invisible when it is
    meant to run. So: a connection whose identifier differs only in case is an error at once
    (on the ISARtec instance, 15.12., "Sentry" instead of "sentry" kept every Sentry error
    away without a word); an active connection whose tool is not classified as read, a call
    that keeps failing, or no call for a while is reported. A watch without a connection of
    its name stays silent: that source is not used on this instance.
    """
    found = []
    stale = timezone.now() - timedelta(minutes=settings.JEEVES_HEALTH_WATCH_STALE_MINUTES)
    for watch in notices.WATCHES:
        key, label = f"watch:{watch.source}", f"Hinweise {watch.label}"
        connection = Connection.objects.filter(slug=watch.connection).first()
        if connection is None:
            near = Connection.objects.filter(slug__iexact=watch.connection, enabled=True).first()
            if near is not None:
                found.append(
                    Finding(
                        key,
                        label,
                        ERROR,
                        f"Kennung „{near.slug}“ statt „{watch.connection}“",
                        f"Die Abfrage sucht die Verbindung „{watch.connection}“ und überspringt "
                        "sie sonst ohne Fehler. Kennung im Admin unter Verbindungen ändern.",
                        URL_CONNECTIONS,
                        immediate=True,
                    )
                )
            continue
        if not connection.enabled:
            continue  # switched off on purpose
        unread = [
            name
            for name in watch.tools
            if not (
                (tool := Tool.objects.filter(connection=connection, name=name).first())
                and tool.is_callable
                and tool.classification == Tool.Classification.READ
            )
        ]
        if unread:
            found.append(
                Finding(
                    key,
                    label,
                    WARN,
                    f"Werkzeug {unread[0]} ist nicht als lesend eingestuft",
                    f"Ohne lesende Einstufung fragt Jeeves {connection.name} nicht ab. "
                    "Unter Verbindungen abgleichen und einstufen.",
                    URL_CONNECTIONS,
                )
            )
            continue
        last = (
            ToolInvocation.objects.filter(connection=connection, tool_name=watch.tool)
            .order_by("-created_at")
            .first()
        )
        if last is None or last.created_at < stale:
            reason = (
                "Noch nie abgefragt"
                if last is None
                else f"Keine Abfrage seit {_when(last.created_at)}"
            )
            found.append(Finding(key, label, WARN, reason, "", URL_CONTROL))
        elif last.status != ToolInvocation.Status.OK:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    f"Abfrage schlägt fehl ({last.error_type or last.get_status_display()})",
                    f"Zuletzt {_when(last.created_at)}. Bis dahin kommen keine neuen Hinweise.",
                    URL_CONNECTIONS,
                )
            )
        else:
            found.append(Finding(key, label, OK, f"Zuletzt {_when(last.created_at)}"))
    return found


def _grace(fields: dict) -> timedelta:
    """How late a schedule may be before it counts as stuck."""
    if fields["schedule_type"] == Schedule.MINUTES:
        return timedelta(minutes=2 * (fields["minutes"] or 1) + 10)
    if fields["schedule_type"] == Schedule.HOURLY:
        return timedelta(hours=2)
    return timedelta(hours=1)


def check_schedules() -> list[Finding]:
    """Every wanted schedule exists, comes up on time and its jobs do not keep failing."""
    found = []
    now = timezone.now()
    window = now - timedelta(hours=settings.JEEVES_HEALTH_FAILURE_WINDOW_HOURS)
    existing = {s.name: s for s in Schedule.objects.filter(name__startswith=schedule_defs.PREFIX)}
    for name, fields in sorted(schedule_defs.wanted().items()):
        key, label = f"schedule:{name}", f"Zeitplan {name.removeprefix(schedule_defs.PREFIX)}"
        schedule = existing.get(name)
        if schedule is None:
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    "Zeitplan fehlt",
                    "Wird beim Deploy angelegt (manage.py sync_schedules).",
                    immediate=True,
                )
            )
            continue
        if schedule.next_run and schedule.next_run < now - _grace(fields):
            found.append(
                Finding(
                    key,
                    label,
                    ERROR,
                    f"Hängt seit {_when(schedule.next_run)}",
                    "Der Worker holt fällige Läufe nicht ab.",
                )
            )
            continue
        # Scheduled runs carry the schedule's name as their group (django-q).
        failures = Failure.objects.filter(group=name, stopped__gte=window)
        count = failures.count()
        if count:
            last = failures.order_by("-stopped").first()
            state = ERROR if count >= settings.JEEVES_HEALTH_FAILURES_ERROR else WARN
            found.append(
                Finding(
                    key,
                    label,
                    state,
                    f"{count}× abgebrochen seit {_when(window)}",
                    f"Zuletzt {_when(last.stopped)}; Einzelheiten im Admin unter Failed tasks.",
                    URL_FAILURES,
                )
            )
            continue
        found.append(Finding(key, label, OK, f"Nächster Lauf {_when(schedule.next_run)}"))
    return found


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def check_deploy() -> list[Finding]:
    """State files of the pull deployment (ADR 0070), mounted read-only into the containers.

    An instance deployed by push has none of them: then there is nothing to report."""
    folder = Path(settings.JEEVES_DEPLOY_STATE_DIR)
    names = ("deployed", "failed", "paused", "last-pull")
    if not folder.is_dir() or not any((folder / n).exists() for n in names):
        return []
    label = "Updates"
    running = settings.JEEVES_REVISION[:12] or "?"
    failed = _read(folder / "failed")
    if failed:
        return [
            Finding(
                "deploy",
                label,
                ERROR,
                f"Update auf {failed[:12]} fehlgeschlagen",
                f"Es läuft weiter {running}. Log: journalctl -t jeeves-deploy. "
                "Der nächste Stand wird wieder versucht.",
                immediate=True,
            )
        ]
    if (folder / "paused").exists():
        return [Finding("deploy", label, WARN, "Updates angehalten", f"Es läuft {running}.")]
    raw = _read(folder / "last-pull")
    last = datetime.fromtimestamp(int(raw), tz=UTC) if raw.isdigit() else None
    stale = timezone.now() - timedelta(minutes=settings.JEEVES_HEALTH_PULL_STALE_MINUTES)
    if last is not None and last < stale:
        return [
            Finding(
                "deploy",
                label,
                ERROR,
                f"Kein Abruf neuer Stände seit {_when(last)}",
                "Läuft jeeves-pull.timer, erreicht der Server GitHub?",
                immediate=True,
            )
        ]
    return [Finding("deploy", label, OK, f"Es läuft {running}", f"Zuletzt geprüft {_when(last)}")]


CHECKS = (
    check_embeddings,
    check_mailboxes,
    check_logins,
    check_write_limits,
    check_budget,
    check_sources,
    check_watches,
    check_schedules,
    check_deploy,
)


def collect() -> list[Finding]:
    """Ask every check. A check that breaks reports itself instead of hiding the others."""
    found = []
    for check in CHECKS:
        try:
            found.extend(check())
        except Exception as exc:  # noqa: BLE001 - one broken check must not stop the others
            name = check.__name__.removeprefix("check_")
            logger.warning("Health check %s failed: %s", name, type(exc).__name__)
            found.append(Finding(f"check:{name}", f"Prüfung {name}", WARN, type(exc).__name__))
    return found


# --- run ----------------------------------------------------------------------------------


def _notify(finding: Finding, row: HealthCheck, previous: str | None, user) -> bool:
    """Raise the notice for an error: at once if deterministic, else from the second run."""
    if finding.state != ERROR or not (finding.immediate or previous == ERROR):
        return False
    notices.raise_internal(
        NOTICE_SOURCE,
        finding.key,
        title=f"{finding.label}: {finding.reason}"[:300],
        reason=finding.label[:120],
        detail=finding.detail[:300],
        url=finding.url or URL_CONTROL,
        on_behalf_of=user,
    )
    return True


def run() -> dict:
    """One pass over all checks (schedule ``jeeves:health``). Returns counts per state."""
    now = timezone.now()
    user = principal()
    findings = collect()
    rows = {row.key: row for row in HealthCheck.objects.all()}
    notified = set()
    with transaction.atomic():
        for finding in findings:
            row = rows.get(finding.key)
            previous = row.state if row else None
            if row is None:
                row = HealthCheck(key=finding.key, since=now)
            elif row.state != finding.state:
                row.since = now
            row.label = finding.label[:120]
            row.state = finding.state
            row.reason = finding.reason[:200]
            row.detail = finding.detail[:300]
            row.url = finding.url[:500]
            row.checked_at = now
            row.save()
            if previous != finding.state:
                _changed(finding, previous, user)
            if _notify(finding, row, previous, user):
                notified.add(finding.key)
        seen = {f.key for f in findings}
        HealthCheck.objects.exclude(key__in=seen).delete()
    erroring = {f.key for f in findings if f.state == ERROR}
    # A notice stays while its check errs (even before the second run raised it); it goes once
    # the check is fine again or no longer reported.
    open_keys = Notice.objects.filter(source=NOTICE_SOURCE, resolved_at__isnull=True).values_list(
        "key", flat=True
    )
    notices.resolve_internal(NOTICE_SOURCE, keys=[k for k in open_keys if k not in erroring])
    counts = {state: sum(f.state == state for f in findings) for state in (OK, WARN, ERROR)}
    counts["notified"] = len(notified)
    return counts


def _changed(finding: Finding, previous: str | None, user) -> None:
    if finding.state == OK and previous in (None, OK):
        return
    log = logger.info if finding.state == OK else logger.warning
    log("Health %s: %s -> %s (%s)", finding.key, previous or "new", finding.state, finding.reason)
    audit.record(
        action="orchestration.health_changed",
        on_behalf_of=user,
        details={"check": finding.key, "from": previous or "", "to": finding.state},
    )


# --- display ------------------------------------------------------------------------------


def overview() -> dict:
    """Stored results for the dashboard and the control room; no probing here.

    ``stale`` means the checks have not run for a while: the worker is probably down, and that
    is the one problem Jeeves cannot report through a notice."""
    rows = sorted(HealthCheck.objects.all(), key=lambda r: (-RANK.get(r.state, 0), r.label))
    checked = max((r.checked_at for r in rows), default=None)
    stale = checked is not None and checked < timezone.now() - _stale_after()
    state = max((r.state for r in rows), key=lambda s: RANK.get(s, 0), default=OK)
    if stale:
        state = ERROR
    return {
        "state": state,
        "stale": stale,
        "checked_at": checked,
        "rows": rows,
        "problems": [r for r in rows if r.state != OK],
        "errors": sum(r.state == ERROR for r in rows),
        "warnings": sum(r.state == WARN for r in rows),
    }


def _stale_after() -> timedelta:
    return timedelta(minutes=3 * settings.JEEVES_HEALTH_INTERVAL_MINUTES + 5)


def state() -> str:
    """Worst state for the header chip, cheap enough for every page. ``""`` before the first
    run (a fresh instance), ``error`` once the checks stopped running."""
    checked = HealthCheck.objects.order_by("-checked_at").values_list("checked_at", flat=True)
    last = checked.first()
    if last is None:
        return ""
    if last < timezone.now() - _stale_after():
        return ERROR
    states = set(HealthCheck.objects.values_list("state", flat=True))
    return ERROR if ERROR in states else WARN if WARN in states else OK
