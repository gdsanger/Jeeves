"""Meetings: prepare an appointment and turn its notes into follow-ups (ADR 0123).

The only place that links an appointment to a matter or contacts, assembles its preparation
and drafts points from its notes. No model call.

- **Linking is the person's:** an appointment of the calendar snapshot (ADR 0049) becomes a
  ``Meeting`` only by a click, with a matter and/or contacts the person typed. Participants and
  bodies are never read, and nothing is inferred: a private appointment without a link shows no
  preparation and no contacts.
- **Preparation** is read from local rows, each entry with its date and a link: the matter's
  mails and files, mails from and to the contacts, open promises, open todos and support cases
  of the matter, decisions of earlier meetings on the same matter or with the same contacts.
  The calendar's freshness (ADR 0113) is shown with it; a page view calls nothing remote.
- **Notes** (typed, or a transcript file read by code through ``jeeves.context.transcripts``)
  are drafted into points by code from marked lines ("Entscheidung:", "Aufgabe:", "Zusage:",
  "Erwartet:"). Each point has a key from its text, unique per meeting and kind: processing
  the notes again keeps taken points, updates nothing twice and creates no duplicate.
- **Follow-ups go through the existing services, only by a click:** a task through
  ``todos.capture`` (attached to the matter), a promise through ``commitments.create``, a
  decision is kept on the meeting. The follow-up mail is a draft built by code from the taken
  points; the person edits it and picks mailbox and recipient, and it leaves only as a
  category C proposal of ``outgoing_mail`` through the normal approval.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.connections.models import MailMessage, SentMail
from jeeves.context import transcripts
from jeeves.context.models import Matter, MatterItem
from jeeves.storage import service as storage

from . import commitments, freshness, matters, outgoing_mail, todos
from .models import (
    CalendarEvent,
    Commitment,
    Meeting,
    MeetingPoint,
    SourceSync,
    SupportCase,
    Todo,
)

CONTACTS_MAX = 10
CONTACT_MAX = 200
NOTES_MAX = 60_000
POINTS_MAX = 60
SHOWN = 8
OLD_DAYS = 30
MAIL_DAYS = 90
UPCOMING_DAYS = 7

MARKERS = (
    (MeetingPoint.Kind.DECISION, "", ("entscheidung", "beschluss", "beschlossen", "e")),
    (MeetingPoint.Kind.TODO, "", ("aufgabe", "todo", "to-do", "to do", "a")),
    (MeetingPoint.Kind.PROMISE, Commitment.Direction.MINE, ("zusage", "zugesagt", "z")),
    (
        MeetingPoint.Kind.PROMISE,
        Commitment.Direction.THEIRS,
        ("erwartet", "warte auf", "wir warten auf"),
    ),
)
_BULLET = re.compile(r"^\s*(?:[-*•–]|\d+[.)])?\s*")
_DUE = re.compile(r"\bbis\s+(?:zum\s+)?(\d{1,2})\.(\d{1,2})\.(\d{2,4})?", re.IGNORECASE)
_WHO = re.compile(
    r"(?:@|\b(?:an|von|für)\s+)([A-ZÄÖÜ][\wÄÖÜäöüß.\-]*(?:\s+[A-ZÄÖÜ][\wÄÖÜäöüß.\-]*){0,3})"
)


class MeetingError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _record(action: str, meeting: Meeting, *, by_user, details: dict | None = None) -> None:
    audit.record(
        action=f"orchestration.{action}",
        on_behalf_of=meeting.on_behalf_of,
        actor_user=by_user,
        object_urn=meeting.urn,
        details=details or {},
    )


# --- Linking -------------------------------------------------------------------------------


def clean_contacts(values) -> list[str]:
    """What the person typed, split at commas or lines, trimmed, without duplicates."""
    if isinstance(values, str):
        values = re.split(r"[,;\n]", values)
    found: list[str] = []
    for value in values or []:
        text = " ".join(str(value).split())[:CONTACT_MAX]
        if text and text.lower() not in (f.lower() for f in found):
            found.append(text)
    if len(found) > CONTACTS_MAX:
        raise MeetingError("Too many contacts.", reason="contacts")
    return found


def for_event(event: CalendarEvent, user) -> Meeting | None:
    return Meeting.objects.filter(
        on_behalf_of=user,
        source=event.source,
        calendar=event.calendar,
        external_id=event.external_id,
    ).first()


def link(event: CalendarEvent, *, by_user, matter: Matter | None = None, contacts=()) -> Meeting:
    """The person links an appointment to a matter and/or contacts (create or change)."""
    if event.on_behalf_of_id != by_user.pk:
        raise MeetingError("Not your appointment.", reason="event")
    if matter is not None and matter.on_behalf_of_id != by_user.pk:
        raise MeetingError("Not your matter.", reason="matter")
    contacts = clean_contacts(contacts)
    if matter is None and not contacts:
        raise MeetingError("A meeting needs a matter or a contact.", reason="empty")
    with transaction.atomic():
        meeting, created = Meeting.objects.update_or_create(
            on_behalf_of=by_user,
            source=event.source,
            calendar=event.calendar,
            external_id=event.external_id,
            defaults={
                "title": event.title,
                "starts_at": event.starts_at,
                "ends_at": event.ends_at,
                "private": event.private,
                "matter": matter,
                "contacts": contacts,
            },
        )
        _record(
            "meeting_linked",
            meeting,
            by_user=by_user,
            details={"created": created, "matter": bool(matter), "contacts": len(contacts)},
        )
    return meeting


def refresh(meeting: Meeting) -> None:
    """Copy title and times again while the appointment is still in the snapshot."""
    event = event_of(meeting)
    if event is None:
        return
    fields = {"title": event.title, "starts_at": event.starts_at, "ends_at": event.ends_at}
    fields["private"] = event.private
    if any(getattr(meeting, k) != v for k, v in fields.items()):
        for name, value in fields.items():
            setattr(meeting, name, value)
        meeting.save(update_fields=[*fields, "updated_at"])


def event_of(meeting: Meeting) -> CalendarEvent | None:
    """The appointment in the snapshot, while it is still there."""
    return CalendarEvent.objects.filter(
        on_behalf_of=meeting.on_behalf_of,
        source=meeting.source,
        calendar=meeting.calendar,
        external_id=meeting.external_id,
    ).first()


def get(pk: int, user) -> Meeting | None:
    return Meeting.objects.filter(pk=pk, on_behalf_of=user).select_related("matter").first()


def upcoming(user, days: int = UPCOMING_DAYS) -> list[dict]:
    """Appointments of the next days from the snapshot, each with its meeting if linked.
    A private appointment without a link offers no preparation."""
    start = timezone.now() - timedelta(hours=2)
    events = CalendarEvent.objects.filter(
        on_behalf_of=user, ends_at__gte=start, starts_at__lte=timezone.now() + timedelta(days=days)
    ).order_by("starts_at", "pk")
    linked = {
        (m.source, m.calendar, m.external_id): m
        for m in Meeting.objects.filter(on_behalf_of=user, ends_at__gte=start)
    }
    rows = []
    for event in events:
        if event.all_day:
            continue
        meeting = linked.get((event.source, event.calendar, event.external_id))
        rows.append(
            {
                "event": event,
                "meeting": meeting,
                "private": event.private,
                "preparable": meeting is not None,
            }
        )
    return rows


def recent(user, limit: int = 20) -> list[Meeting]:
    return list(
        Meeting.objects.filter(on_behalf_of=user, ends_at__lt=timezone.now())
        .select_related("matter")
        .order_by("-starts_at")[:limit]
    )


# --- Preparation ---------------------------------------------------------------------------


def _age(at, now) -> dict:
    if at is None:
        return {"at": None, "days": None, "old": False}
    days = (now - at).days
    return {"at": at, "days": max(days, 0), "old": days > OLD_DAYS}


def _addresses(contacts: list[str]) -> list[str]:
    return [c.lower() for c in contacts if "@" in c]


def _names(contacts: list[str]) -> list[str]:
    return [c for c in contacts if "@" not in c]


def _communication(meeting: Meeting, now) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    if meeting.matter is not None:
        for row in matters.rows(meeting.matter):
            info = row["info"]
            if info.kind not in ("mail", "upload") or not info.known or info.removed:
                continue
            seen.add(str(info.urn))
            rows.append(
                {
                    "kind": info.kind,
                    "title": info.title,
                    "who": getattr(info, "sender", "") or "",
                    "path": reverse("web:source", args=[info.urn]),
                    **_age(row["at"], now),
                }
            )
    since = now - timedelta(days=MAIL_DAYS)
    addresses = _addresses(meeting.contacts)
    if addresses:
        received = Q()
        sent = Q()
        for address in addresses:
            received |= Q(sender__iexact=address)
            sent |= Q(recipient__iexact=address)
        for mail in MailMessage.objects.filter(received, received_at__gte=since).order_by(
            "-received_at"
        )[:SHOWN]:
            if str(mail.urn) in seen:
                continue
            rows.append(
                {
                    "kind": "mail",
                    "title": mail.subject or "(ohne Betreff)",
                    "who": mail.sender,
                    "path": reverse("web:source", args=[str(mail.urn)]),
                    **_age(mail.received_at, now),
                }
            )
        for mail in SentMail.objects.filter(sent, sent_at__gte=since).order_by("-sent_at")[:SHOWN]:
            rows.append(
                {
                    "kind": "sent",
                    "title": mail.subject or "(ohne Betreff)",
                    "who": mail.recipient,
                    "path": reverse("web:follow_ups") + f"#gesendet-{mail.pk}",
                    **_age(mail.sent_at, now),
                }
            )
    rows.sort(key=lambda r: r["at"] or now - timedelta(days=3650), reverse=True)
    return rows[: SHOWN * 2]


def _promises(meeting: Meeting, now) -> list[dict]:
    query = Q(matter=meeting.matter) if meeting.matter is not None else Q(pk__in=[])
    for contact in meeting.contacts:
        query |= Q(counterparty__icontains=contact)
    found = Commitment.objects.filter(
        query, on_behalf_of=meeting.on_behalf_of, status__in=Commitment.OPEN
    ).order_by("due_on", "pk")[:SHOWN]
    today = timezone.localdate()
    return [
        {
            "commitment": c,
            "overdue": bool(c.due_on and c.due_on < today),
            "path": reverse("web:commitment", args=[c.pk]),
            **_age(c.created_at, now),
        }
        for c in found
    ]


def _open_issues(meeting: Meeting, now) -> list[dict]:
    rows = []
    if meeting.matter is None:
        return rows
    todo_ids = [
        int(item.urn.rsplit(":", 1)[1])
        for item in meeting.matter.items.filter(
            urn__startswith="jeeves:todo:", state=MatterItem.State.ATTACHED
        )
        if item.urn.rsplit(":", 1)[1].isdigit()
    ]
    for todo in Todo.objects.filter(pk__in=todo_ids, status=Todo.Status.OPEN)[:SHOWN]:
        rows.append(
            {
                "kind": "todo",
                "title": todo.title,
                "path": reverse("web:todo", args=[todo.pk]),
                **_age(todo.created_at, now),
            }
        )
    for case in SupportCase.objects.filter(
        matter_urn=str(meeting.matter.urn), status__in=SupportCase.OPEN
    )[:SHOWN]:
        rows.append(
            {
                "kind": "support",
                "title": str(case),
                "path": reverse("web:support_case", args=[case.pk]),
                **_age(case.created_at, now),
            }
        )
    return rows


def _decisions(meeting: Meeting, now) -> list[dict]:
    query = Q(pk__in=[])
    if meeting.matter is not None:
        query |= Q(meeting__matter=meeting.matter)
    for contact in meeting.contacts:
        query |= Q(meeting__contacts__icontains=contact)
    points = (
        MeetingPoint.objects.filter(
            query,
            meeting__on_behalf_of=meeting.on_behalf_of,
            kind=MeetingPoint.Kind.DECISION,
            status=MeetingPoint.Status.TAKEN,
        )
        .exclude(meeting=meeting)
        .select_related("meeting")
        .order_by("-meeting__starts_at")[:SHOWN]
    )
    return [
        {
            "point": p,
            "path": reverse("web:meeting", args=[p.meeting_id]),
            **_age(p.meeting.starts_at, now),
        }
        for p in points
    ]


def _calendar_freshness(meeting: Meeting) -> list[dict]:
    """The calendar's freshness (ADR 0113) as a list for ``_freshness.html``; empty if unknown."""
    key = f"{meeting.source}|{meeting.calendar}"
    row = SourceSync.objects.filter(kind=SourceSync.Kind.CALENDAR, key=key).first()
    if row is None:
        return []
    return [freshness.status(SourceSync.Kind.CALENDAR, key, row.label, row, now=timezone.now())]


def preparation(meeting: Meeting) -> dict:
    """Everything the preparation page shows. Read only, local rows only."""
    now = timezone.now()
    return {
        "communication": _communication(meeting, now),
        "promises": _promises(meeting, now),
        "issues": _open_issues(meeting, now),
        "decisions": _decisions(meeting, now),
        "calendar": _calendar_freshness(meeting),
        "built_at": now,
    }


# --- Notes ---------------------------------------------------------------------------------


def _normal(text: str) -> str:
    return " ".join(text.lower().split())


def key_of(kind: str, text: str) -> str:
    return hashlib.sha256(f"{kind}\n{_normal(text)}".encode()).hexdigest()


def _due(text: str, today: date) -> date | None:
    match = _DUE.search(text)
    if not match:
        return None
    day, month, year = match.groups()
    year = int(year) if year else today.year
    if year < 100:
        year += 2000
    try:
        found = date(year, int(month), int(day))
    except ValueError:
        return None
    if not match.group(3) and found < today - timedelta(days=60):
        found = found.replace(year=found.year + 1)
    return found


def _who(text: str) -> str:
    match = _WHO.search(text)
    return match.group(1).strip() if match else ""


def draft_points(notes: str, *, today: date) -> list[dict]:
    """Points from marked lines of the notes. Pure. Unmarked lines are left alone."""
    found: list[dict] = []
    keys: set[tuple[str, str]] = set()
    for line in (notes or "").splitlines():
        body = _BULLET.sub("", line, count=1).strip()
        if ":" not in body:
            continue
        head, _sep, rest = body.partition(":")
        rest = rest.strip()
        if not rest:
            continue
        for kind, direction, words in MARKERS:
            if _normal(head) in words:
                key = key_of(kind, rest)
                if (kind, key) in keys:
                    break
                keys.add((kind, key))
                found.append(
                    {
                        "kind": kind,
                        "direction": direction,
                        "text": rest[:500],
                        "who": _who(rest)[:200],
                        "due_on": _due(rest, today),
                        "key": key,
                    }
                )
                break
        if len(found) >= POINTS_MAX:
            break
    return found


def read_transcript(uploaded_file, *, by_user) -> tuple[str, str]:
    """A transcript (.vtt) or Word file, stored the usual way and read by code. Returns its
    URN and its text."""
    file_kind = transcripts.kind(getattr(uploaded_file, "content_type", ""), uploaded_file.name)
    if not file_kind:
        raise MeetingError("Not a transcript.", reason="kind")
    try:
        upload, _created = storage.store(uploaded_file, uploaded_by=by_user)
    except storage.UploadRejected as exc:
        raise MeetingError("Upload refused.", reason=exc.reason) from exc
    uploaded_file.seek(0)
    try:
        text = transcripts.extract(uploaded_file.read(), file_kind)
    except transcripts.TranscriptError as exc:
        raise MeetingError("Transcript unreadable.", reason="unreadable") from exc
    return str(upload.urn), text


def save_notes(meeting: Meeting, notes: str, *, by_user, transcript_urn: str = "") -> dict:
    """Store the notes and draft points from them. Taken or dismissed points stay as they are;
    drafts whose line is gone are removed; nothing is created twice."""
    notes = (notes or "").strip()
    if len(notes) > NOTES_MAX:
        raise MeetingError("Notes too long.", reason="too_long")
    drafted = draft_points(notes, today=timezone.localdate())
    with transaction.atomic():
        meeting = Meeting.objects.select_for_update().get(pk=meeting.pk)
        meeting.notes = notes
        if transcript_urn:
            meeting.transcript_urn = transcript_urn
        meeting.processed_at = timezone.now()
        meeting.save(update_fields=["notes", "transcript_urn", "processed_at", "updated_at"])
        existing = {(p.kind, p.key): p for p in meeting.points.all()}
        wanted = set()
        created = 0
        for position, point in enumerate(drafted):
            wanted.add((point["kind"], point["key"]))
            row = existing.get((point["kind"], point["key"]))
            if row is None:
                MeetingPoint.objects.create(
                    meeting=meeting,
                    kind=point["kind"],
                    key=point["key"],
                    text=point["text"],
                    who=point["who"],
                    due_on=point["due_on"],
                    direction=point["direction"],
                    position=position,
                )
                created += 1
            elif row.status == MeetingPoint.Status.DRAFT and row.position != position:
                row.position = position
                row.save(update_fields=["position"])
        removed = 0
        for pair, row in existing.items():
            if pair not in wanted and row.status == MeetingPoint.Status.DRAFT:
                row.delete()
                removed += 1
        _record(
            "meeting_notes_saved",
            meeting,
            by_user=by_user,
            details={"points": len(drafted), "created": created, "removed": removed},
        )
    return {"points": len(drafted), "created": created, "removed": removed}


def points(meeting: Meeting) -> dict:
    rows = list(meeting.points.all())
    return {
        kind: [p for p in rows if p.kind == kind]
        for kind in (
            MeetingPoint.Kind.DECISION,
            MeetingPoint.Kind.TODO,
            MeetingPoint.Kind.PROMISE,
        )
    }


def _todo_text(point: MeetingPoint, meeting: Meeting) -> str:
    lines = [point.text]
    if point.who:
        lines.append(f"Wer: {point.who}")
    if point.due_on:
        lines.append(f"Bis: {point.due_on:%d.%m.%Y}")
    lines += ["", f"Aus der Besprechung „{meeting.title}“ am {_local(meeting):%d.%m.%Y}"]
    return "\n".join(lines)


def _local(meeting: Meeting):
    return timezone.localtime(meeting.starts_at)


def take(point: MeetingPoint, *, by_user, counterparty: str = "") -> MeetingPoint:
    """Take one drafted point over, at most once: a todo, a promise or a kept decision."""
    meeting = point.meeting
    if meeting.on_behalf_of_id != by_user.pk:
        raise MeetingError("Not your meeting.", reason="meeting")
    try:
        with transaction.atomic():
            point = MeetingPoint.objects.select_for_update().get(pk=point.pk)
            if point.status != MeetingPoint.Status.DRAFT:
                return point
            target = ""
            if point.kind == MeetingPoint.Kind.TODO:
                todo = todos.capture(_todo_text(point, meeting), by_user=by_user)
                if point.due_on:
                    todos.update(todo, {"due_on": point.due_on}, by_user=by_user)
                if meeting.matter is not None:
                    matters.attach(meeting.matter, str(todo.urn), by_user=by_user)
                target = str(todo.urn)
            elif point.kind == MeetingPoint.Kind.PROMISE:
                who = (counterparty or point.who or "").strip()
                if not who:
                    raise MeetingError("Who is missing.", reason="who")
                try:
                    commitment = commitments.create(
                        by_user=by_user,
                        direction=point.direction or Commitment.Direction.MINE,
                        what=point.text[:300],
                        counterparty=who[:200],
                        due_on=point.due_on,
                        source_urn=str(meeting.urn),
                        matter=meeting.matter,
                    )
                except commitments.CommitmentError as exc:
                    raise MeetingError("Promise refused.", reason=exc.reason) from exc
                target = str(commitment.urn)
            point.status = MeetingPoint.Status.TAKEN
            point.target_urn = target
            point.save(update_fields=["status", "target_urn"])
            _record(
                "meeting_point_taken",
                meeting,
                by_user=by_user,
                details={"kind": point.kind, "target": target},
            )
    except IntegrityError as exc:  # pragma: no cover - a parallel click
        raise MeetingError("Taken in parallel.", reason="parallel") from exc
    return point


def dismiss(point: MeetingPoint, *, by_user) -> MeetingPoint:
    if point.meeting.on_behalf_of_id != by_user.pk:
        raise MeetingError("Not your meeting.", reason="meeting")
    if point.status == MeetingPoint.Status.DRAFT:
        point.status = MeetingPoint.Status.DISMISSED
        point.save(update_fields=["status"])
    return point


# --- Follow-up mail ------------------------------------------------------------------------


def mail_draft(meeting: Meeting) -> dict:
    """Subject and text of a follow-up mail, built by code from the points the person kept.
    Only a draft: the person edits it, and it leaves only through ``outgoing_mail``."""
    taken = [p for p in meeting.points.all() if p.status == MeetingPoint.Status.TAKEN]
    lines = ["Hallo,", "", "vielen Dank für das Gespräch. Hier die Ergebnisse:"]
    labels = (
        (MeetingPoint.Kind.DECISION, "Entscheidungen"),
        (MeetingPoint.Kind.TODO, "Aufgaben"),
        (MeetingPoint.Kind.PROMISE, "Zusagen"),
    )
    for kind, label in labels:
        rows = [p for p in taken if p.kind == kind]
        if not rows:
            continue
        lines += ["", f"{label}:"]
        for p in rows:
            extra = []
            if p.who:
                extra.append(p.who)
            if p.due_on:
                extra.append(f"bis {p.due_on:%d.%m.%Y}")
            lines.append(f"- {p.text}" + (f" ({', '.join(extra)})" if extra else ""))
    lines += ["", "Viele Grüße"]
    title = meeting.title or "Besprechung"
    return {
        "subject": f"Ergebnisse: {title} am {_local(meeting):%d.%m.%Y}"[:250],
        "text": "\n".join(lines),
        "recipients": _addresses(meeting.contacts),
        "empty": not taken,
    }


def propose_mail(meeting: Meeting, *, by_user, to: str, subject: str, text: str, sender: str = ""):
    """The follow-up mail as a category C proposal (ADR 0074). The recipient must be one of the
    meeting's contacts, the person's own choice; nothing is sent before approval."""
    if to.strip().lower() not in _addresses(meeting.contacts):
        raise MeetingError("Recipient is not a contact of the meeting.", reason="recipient")
    proposal = outgoing_mail.propose(
        by_user=by_user,
        kind="new",
        text=text,
        to=to,
        subject=subject,
        sender=sender,
        matter_id=meeting.matter_id,
        origin="meeting",
    )
    _record("meeting_mail_proposed", meeting, by_user=by_user, details={"proposal": proposal.pk})
    return proposal
