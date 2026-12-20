"""How fresh is what a tile shows? (ADR 0113)

Scheduled jobs read notice watches and calendars. After each attempt the
job calls ``record`` once: when it tried, when it last read the source *completely*, how many
entries came back, whether the answer was complete and a safe error code if it failed. One
``SourceSync`` row per source (a watch such as ``kigis-invoices`` or ``kigis-tasks``, or one
calendar), so one failing source never hides behind another that works.

``status`` judges the row at display time against the configured polling interval: a source that
was not read completely for two intervals is *stale*, also when the worker is down and nobody
records anything any more. A view calls ``status``; it never calls a remote system. Code only, no
model.

- A successful empty answer is a success with count 0 ("leer"); a source nobody has read yet is
  "never" (``noch nie gelesen``). The two are never mixed up.
- A failed attempt keeps the last snapshot and does not touch ``last_success_at``.
- A partial answer (more pages than one read takes) is recorded as partial: it does not move
  ``last_success_at``, and the callers resolve or delete nothing it did not list.
- Error codes are short machine words (``tool_error``, ``refused_*``, ``unreadable``), never a
  message from the remote system, so nothing private reaches the page or the briefing.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .models import SourceSync

# A source is stale after this many missed polling intervals (ADR 0113).
MISSED_INTERVALS = 2
# Consecutive attempts without a complete read from which a problem is called persistent.
PERSISTENT_FAILURES = 3
PARTIAL = "partial"
CONTROL_ROOM_ANCHOR = "#gesundheit"

_CODE = re.compile(r"[^a-z0-9_]+")


def safe_code(value, default: str = "error") -> str:
    """A short code made of ``a-z 0-9 _``: what the page may show about a failure."""
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}|(?:HTTP|MCP) -?[0-9]+", str(value or "")):
        return default
    code = _CODE.sub("_", value.lower()).strip("_")[:40]
    return code or default


def interval_minutes(kind: str) -> int:
    if kind == SourceSync.Kind.CALENDAR:
        return settings.JEEVES_CALENDAR_INTERVAL_MINUTES
    return settings.JEEVES_NOTICES_INTERVAL_MINUTES


@transaction.atomic
def record(
    kind: str, key: str, label: str, *, count: int | None = None, complete: bool = True, error=""
) -> SourceSync:
    """Note one attempt. ``error`` set: it failed. Else ``complete`` False: only a part was read."""
    now = timezone.now()
    row, _created = SourceSync.objects.select_for_update().get_or_create(
        kind=kind, key=key, defaults={"label": label[:200], "last_attempt_at": now}
    )
    row.label, row.last_attempt_at = label[:200], now
    if error:
        row.error_code = safe_code(error)
        row.failures += 1
    elif not complete:
        row.error_code, row.last_result_count, row.complete = PARTIAL, count, False
        row.failures += 1
    else:
        row.error_code, row.last_result_count, row.complete = "", count, True
        row.last_success_at, row.failures = now, 0
    row.save()
    return row


def _time(value) -> str:
    return f"{timezone.localtime(value):%d.%m. %H:%M}"


def _message(state: str, row: SourceSync | None) -> str:
    if state == "never":
        return _("noch nie gelesen")
    since = _time(row.last_success_at) if row.last_success_at else ""
    count = row.last_result_count or 0
    if state == "stale":
        text = _("veraltet, zuletzt vollständig gelesen %(t)s") % {"t": since}
        if not row.complete:
            text += ", " + _("unvollständige Daten")
        return text
    if state == "failed":
        return _("Lesen fehlgeschlagen (%(code)s), noch nie erfolgreich") % {"code": row.error_code}
    if state == PARTIAL:
        base = _("unvollständig gelesen (%(n)d Einträge), nichts wird als erledigt gewertet") % {
            "n": count
        }
        return base + (
            ", " + _("zuletzt vollständig %(t)s") % {"t": since}
            if since
            else ", " + _("noch nie vollständig")
        )
    if row.last_result_count == 0:
        text = _("leer, Stand %(t)s") % {"t": since}
    else:
        text = ngettext("%(n)d Eintrag, Stand %(t)s", "%(n)d Einträge, Stand %(t)s", count) % {
            "n": count,
            "t": since,
        }
    if row.error_code:
        text += ", " + _("letzter Versuch fehlgeschlagen (%(code)s)") % {"code": row.error_code}
    return text


def statuses(kind: str, labels: dict, *, ready=None) -> list[dict]:
    """One local query and one clock reading for all sources of a tile."""
    rows = {r.key: r for r in SourceSync.objects.filter(kind=kind, key__in=labels)}
    now = timezone.now()
    return [
        status(kind, key, label, rows.get(key), now=now)
        for key, label in labels.items()
        if ready is None or key in ready or key in rows
    ]


def status(kind: str, key: str, label: str, row: SourceSync | None, *, now) -> dict:
    """The state of one source, judged now: never, fresh, partial, stale or failed."""
    if row is None:
        state = "never"
    elif row.last_success_at is None:
        state = PARTIAL if row.error_code == PARTIAL else "failed"
    elif now - row.last_success_at >= timedelta(minutes=MISSED_INTERVALS * interval_minutes(kind)):
        state = "stale"
    elif not row.complete:
        state = PARTIAL
    else:
        state = "fresh"
    failures = row.failures if row else 0
    warn = state != "fresh"
    persistent = state == "stale" or (failures >= PERSISTENT_FAILURES)
    return {
        "key": key,
        "label": label,
        "state": state,
        "warn": warn,
        "persistent": persistent,
        "empty": state == "fresh" and row.last_result_count == 0,
        "count": row.last_result_count if row else None,
        "last_attempt_at": row.last_attempt_at if row else None,
        "last_success_at": row.last_success_at if row else None,
        "error": row.error_code if row else "",
        "message": _message(state, row),
        "path": reverse("web:control_room") + CONTROL_ROOM_ANCHOR if persistent else "",
    }
