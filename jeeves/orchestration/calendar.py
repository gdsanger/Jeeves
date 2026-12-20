"""Appointments from calendars for the dashboard (ADR 0049).

``sync_calendars`` (schedule ``jeeves:calendar``, every 5 minutes) reads the next days of each
calendar source through the tool gate and keeps a snapshot in ``CalendarEvent``. Read only: no
model call, no write tool, no task, and Jeeves never writes to a calendar.

A source is one Microsoft 365 connection whose built-in tool ``list_calendar_events`` is
classified as *read*. It reads the calendars ``m365_tools.calendar_addresses`` names for the
connection. Other kinds of source (an ICS link with free/busy only) can be added as another
``Source`` without touching the snapshot or the dashboard.

A failed read keeps the calendar's last snapshot: only a successful, complete answer may remove
an appointment (an answer cut at the page limit is partial and removes nothing). Each attempt
is recorded per calendar in ``freshness`` (ADR 0113); an empty calendar read successfully is
"leer", one never read is "noch nie gelesen".
A source that is no longer set up (connection disabled, tool not classified as
read, calendar no longer listed) loses its appointments, since nobody keeps them current.
Appointments that ended before today are removed on every run.
"""

from __future__ import annotations

import json
import logging
import time as clock
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import NamedTuple
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jeeves.audit import service as audit
from jeeves.connections.m365_tools import calendar_addresses
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.core.principal import principal

from . import freshness
from .models import CalendarEvent, SourceSync

logger = logging.getLogger(__name__)

M365_TOOL = "list_calendar_events"
M365_PREFIX = "m365:"


@dataclass(frozen=True)
class EventData:
    key: str
    title: str
    starts_at: datetime
    ends_at: datetime
    all_day: bool = False
    location: str = ""
    show_as: str = ""
    private: bool = False
    url: str = ""
    join_url: str = ""


@dataclass(frozen=True)
class Source:
    """One calendar of one source: ``name`` is stored as ``CalendarEvent.source``."""

    name: str
    label: str
    calendar: str
    connection: Connection


def _https(value) -> str:
    """Only plain https links leave a calendar; anything else is dropped."""
    if not isinstance(value, str) or not value or len(value) > 1000:
        return ""
    parsed = urlparse(value)
    return value if parsed.scheme == "https" and parsed.netloc else ""


def _text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _aware(value) -> datetime | None:
    parsed = parse_datetime(value) if isinstance(value, str) else None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _local_midnight(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def parse_m365_event(entry: dict) -> EventData | None:
    """One entry of ``list_calendar_events``. Pure; anything unreadable is skipped.

    Graph keeps all-day appointments at midnight without a real time zone; their date is taken
    as it stands and placed at local midnight, so an all-day appointment on the 13th stays on
    the 13th in Europe/Berlin."""
    key = entry.get("id")
    if not isinstance(key, str) or not key or len(key) > 512:
        return None
    starts_at, ends_at = _aware(entry.get("start")), _aware(entry.get("end"))
    if starts_at is None or ends_at is None or ends_at < starts_at:
        return None
    all_day = entry.get("all_day") is True
    if all_day:
        first, last = starts_at.date(), ends_at.date()
        starts_at, ends_at = _local_midnight(first), _local_midnight(max(last, first))
    return EventData(
        key=key,
        title=_text(entry.get("subject"), 300),
        starts_at=starts_at,
        ends_at=ends_at,
        all_day=all_day,
        location=_text(entry.get("location"), 200),
        show_as=_text(entry.get("show_as"), 20),
        private=entry.get("private") is True,
        url=_https(entry.get("web_link")),
        join_url=_https(entry.get("join_url")),
    )


def _answer(result: ToolResult) -> dict | None:
    if isinstance(result.structured, dict) and isinstance(result.structured.get("events"), list):
        return result.structured
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("events"), list):
            return value
    return None


def _m365_ready(connection: Connection) -> bool:
    tool = Tool.objects.filter(connection=connection, name=M365_TOOL).first()
    return bool(
        connection.enabled
        and tool is not None
        and tool.is_callable
        and tool.classification == Tool.Classification.READ
    )


def sources() -> Iterator[Source]:
    """Every calendar Jeeves reads now."""
    for connection in Connection.objects.filter(kind=Connection.Kind.M365, enabled=True):
        if not _m365_ready(connection):
            continue
        for address in calendar_addresses(connection):
            yield Source(
                name=f"{M365_PREFIX}{connection.slug}"[:64],
                label=connection.name,
                calendar=address,
                connection=connection,
            )


def labels() -> dict[str, str]:
    """Display name of each source name, for the dashboard."""
    return {
        f"{M365_PREFIX}{c.slug}": c.name
        for c in Connection.objects.filter(kind=Connection.Kind.M365)
    }


class Read(NamedTuple):
    """One read: the appointments (None if it failed), whether the answer was complete and,
    after a failure, a safe error code (ADR 0113)."""

    found: list[EventData] | None
    complete: bool = True
    error: str = ""


def read(source: Source, first: date, days: int, *, on_behalf_of) -> Read:
    """The appointments of one calendar; ``found`` is None if the read failed."""
    try:
        result = call_tool(
            source.connection,
            M365_TOOL,
            {"calendar": source.calendar, "start": first.isoformat(), "days": days},
            on_behalf_of=on_behalf_of,
        )
    except ToolRefused as exc:
        logger.warning("Calendar %s failed: %s", source.name, type(exc).__name__)
        return Read(None, False, f"refused_{exc.reason}")
    except McpError as exc:
        logger.warning("Calendar %s failed: %s", source.name, type(exc).__name__)
        return Read(None, False, exc.error_type or "mcp_error")
    if result.is_error:
        return Read(None, False, "tool_error")
    answer = _answer(result)
    if answer is None:
        return Read(None, False, "unreadable")
    raw = [e for e in answer["events"] if isinstance(e, dict)]
    found = [data for data in (parse_m365_event(e) for e in raw) if data]
    if answer["events"] and not found:
        # Nothing readable in a non-empty answer: a changed format, not an empty calendar.
        logger.warning("Calendar %s: no readable entry in %d", source.name, len(raw))
        return Read(None, False, "unreadable")
    return Read(found, answer.get("truncated") is not True)


def apply(
    source: Source, found: list[EventData], *, on_behalf_of, complete: bool = True
) -> tuple[int, int]:
    """Replace the snapshot of one calendar. Returns (added, removed).

    With ``complete=False`` (Graph had more pages) nothing is removed: what the answer does not
    list is unseen, not gone."""
    now = timezone.now()
    added = 0
    with transaction.atomic():
        keys = []
        for data in found:
            keys.append(data.key)
            _event, created = CalendarEvent.objects.update_or_create(
                source=source.name,
                calendar=source.calendar,
                external_id=data.key,
                defaults={
                    "title": data.title,
                    "starts_at": data.starts_at,
                    "ends_at": data.ends_at,
                    "all_day": data.all_day,
                    "location": data.location,
                    "show_as": data.show_as,
                    "private": data.private,
                    "url": data.url,
                    "join_url": data.join_url,
                    "on_behalf_of": on_behalf_of,
                    "last_seen_at": now,
                },
            )
            added += created
        removed = 0
        if complete:
            removed, _ = (
                CalendarEvent.objects.filter(source=source.name, calendar=source.calendar)
                .exclude(external_id__in=keys)
                .delete()
            )
    return added, removed


def freshness_key(source: Source) -> str:
    """The key of a calendar in ``SourceSync``: the connection's source name and the calendar."""
    return f"{source.name}|{source.calendar}"


def freshness_label(source: Source) -> str:
    return f"{source.label} · {source.calendar}"


def sync_calendars() -> dict:
    """One run of ``jeeves:calendar``. Returns counts for tests and logs."""
    user = principal()
    first = timezone.localdate()
    days = settings.JEEVES_CALENDAR_DAYS
    started = clock.monotonic()
    wanted = list(sources())
    stats = {"read": 0, "failed": 0, "skipped": 0, "added": 0, "removed": 0, "partial": 0}
    for source in wanted:
        if clock.monotonic() - started > settings.JEEVES_CALENDAR_BUDGET_SECONDS:
            stats["skipped"] += 1  # read on the next run; the old snapshot stays meanwhile
            continue
        result = read(source, first, days, on_behalf_of=user)
        key, label = freshness_key(source), freshness_label(source)
        if result.found is None:
            freshness.record(SourceSync.Kind.CALENDAR, key, label, error=result.error)
            stats["failed"] += 1
            continue
        stats["read"] += 1
        added, removed = apply(source, result.found, on_behalf_of=user, complete=result.complete)
        freshness.record(
            SourceSync.Kind.CALENDAR,
            key,
            label,
            count=len(result.found),
            complete=result.complete,
        )
        stats["partial"] += not result.complete
        stats["added"] += added
        stats["removed"] += removed
        if added or removed:
            audit.record(
                action="orchestration.calendar_synced",
                on_behalf_of=user,
                object_urn=source.connection.urn,
                details={"source": source.name, "added": added, "removed": removed},
            )
    # Appointments that are over, and calendars nobody reads any more.
    names = {s.name for s in wanted}
    stale = Q(ends_at__lt=_local_midnight(first)) | ~Q(source__in=names)
    for name in names:
        stale |= Q(source=name) & ~Q(calendar__in=[s.calendar for s in wanted if s.name == name])
    stats["removed"] += CalendarEvent.objects.filter(stale).delete()[0]
    return stats
