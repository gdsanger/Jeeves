"""Quick capture from a phone or the desktop (ADR 0124).

The only place a quick capture becomes an item. It adds no new store: a task goes through
``todos.capture``, files go the usual upload way (store, index, ``upload.received``), a note is
a small text file stored and indexed the same way, a matter is filled through ``matters``.

- **One capture, one item.** The form carries a ``capture_id`` made when it is shown; a retry
  of an interrupted submission sends the same id, and a second submission returns the first
  result. The id is claimed in the same transaction that creates the item.
- **Dates and people are inferred by code and only proposed.** ``infer`` reads "heute",
  "morgen", weekdays, "dd.mm." and "@Name"/"mit Name"; the person sees and edits them before
  sending, and only what they send is used. No model is called.
- **Shared files** (share target, switched on by ``JEEVES_SHARE_FILES`` after a test on the
  real devices) are stored when they arrive and handled like the other files on submit.
- **Recording** in the app is not offered: dictation uses the device keyboard, so a denied
  microphone never blocks text entry.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.context.models import Matter
from jeeves.storage import service as storage
from jeeves.storage.models import Upload

from . import matters, service, todos
from .models import Capture

TEXT_MAX = todos.TEXT_MAX
FILES_MAX = 10
PEOPLE_MAX = 5
WEEKDAYS = ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag")

_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?!\d)")
_WORD = re.compile(r"\b(übermorgen|morgen|heute|" + "|".join(WEEKDAYS) + r")\b", re.IGNORECASE)
_PERSON = re.compile(
    r"(?:@|\b(?:mit|an|für|von)\s+)([A-ZÄÖÜ][\wÄÖÜäöüß.\-]*(?:\s+[A-ZÄÖÜ][\wÄÖÜäöüß.\-]*)?)"
)


class CaptureError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def new_id() -> str:
    return str(uuid.uuid4())


def parse_id(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


# --- Inference (proposals only) ------------------------------------------------------------


def _date(text: str, today: date) -> date | None:
    match = _DATE.search(text)
    if match:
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
    match = _WORD.search(text)
    if not match:
        return None
    word = match.group(1).lower()
    if word == "heute":
        return today
    if word == "morgen":
        return today + timedelta(days=1)
    if word == "übermorgen":
        return today + timedelta(days=2)
    ahead = (WEEKDAYS.index(word) - today.weekday()) % 7
    return today + timedelta(days=ahead or 7)


def infer(text: str, *, today: date) -> dict:
    """Date and people mentioned in the text, as proposals for the person to check."""
    text = text or ""
    people: list[str] = []
    for match in _PERSON.finditer(text):
        name = match.group(1).strip()
        if name.lower() not in (p.lower() for p in people):
            people.append(name)
        if len(people) >= PEOPLE_MAX:
            break
    return {"due_on": _date(text, today), "people": people}


def clean_people(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    found: list[str] = []
    for item in value or []:
        name = " ".join(str(item).split())[:100]
        if name and name.lower() not in (p.lower() for p in found):
            found.append(name)
    return found[:PEOPLE_MAX]


# --- Submit --------------------------------------------------------------------------------


def _store(uploaded, *, by_user, contexts=()) -> Upload:
    """The usual upload way: store, index, one ``upload.received`` for a new file."""
    try:
        upload, created = storage.store(uploaded, uploaded_by=by_user)
    except storage.UploadRejected as exc:
        raise CaptureError("Upload refused.", reason=exc.reason) from exc
    _process(upload, created=created, by_user=by_user, contexts=contexts)
    return upload


def _process(upload: Upload, *, created: bool, by_user, contexts=()) -> None:
    service.index_upload(upload)
    if created:
        service.accept_event(
            source="upload",
            external_id=f"{upload.sha256}:{timezone.now().isoformat()}",
            type="upload.received",
            on_behalf_of=by_user,
            object_urn=str(upload.urn),
            payload={
                "filename": upload.original_name,
                "content_type": upload.content_type,
                "capture": True,
            },
            contexts=list(contexts),
        )


def store_shared(files, *, by_user) -> list[Upload]:
    """Files from the share target are stored on arrival (content-addressed, so a retry stores
    nothing twice) and processed on submit."""
    stored = []
    for uploaded in list(files)[:FILES_MAX]:
        try:
            upload, _created = storage.store(uploaded, uploaded_by=by_user)
        except storage.UploadRejected:
            continue
        stored.append(upload)
    return stored


def _lines(text: str, *, link: str, people: list[str], names: list[str]) -> str:
    lines = [text.strip()] if text.strip() else []
    if link:
        lines.append(f"Link: {link}")
    if people:
        lines.append(f"Wer: {', '.join(people)}")
    if names:
        lines.append(f"Dateien: {', '.join(names)}")
    return "\n".join(lines)


def _note(body: str, *, by_user) -> Upload:
    stamp = timezone.localtime().strftime("%Y-%m-%d %H-%M")
    data = body.encode()
    if len(data) > 64_000:
        raise CaptureError("Note too long.", reason="too_long")
    note = SimpleUploadedFile(f"Notiz {stamp}.md", data, content_type="text/markdown")
    upload, created = storage.store(note, uploaded_by=by_user)
    _process(upload, created=created, by_user=by_user)
    return upload


def submit(
    capture_id,
    *,
    by_user,
    kind: str,
    text: str = "",
    link: str = "",
    files=(),
    shared=(),
    due_on: date | None = None,
    people=(),
    matter: Matter | None = None,
    matter_title: str = "",
    typed: bool = False,
) -> tuple[Capture, bool]:
    """Create the one item of this capture. Returns ``(capture, created)``; ``created`` is
    False when the id was used already (a retry), and then nothing is done again. ``typed``: the
    person wrote the text here; text another app shared is not their own words (ADR 0146)."""
    key = parse_id(capture_id)
    if key is None:
        raise CaptureError("Missing capture id.", reason="id")
    if kind not in Capture.Kind.values:
        raise CaptureError("Unknown kind.", reason="kind")
    existing = Capture.objects.filter(on_behalf_of=by_user, capture_id=key).first()
    if existing is not None:
        return existing, False
    text = (text or "").strip()
    link = (link or "").strip()
    people = clean_people(people)
    files = list(files)
    shared = [u for u in shared if u.uploaded_by_id == by_user.pk]
    if len(files) + len(shared) > FILES_MAX:
        raise CaptureError("Too many files.", reason="files")
    if kind == Capture.Kind.TODO and not (text or link):
        raise CaptureError("A task needs text.", reason="empty")
    if kind == Capture.Kind.NOTE and not (text or link or files or shared):
        raise CaptureError("Nothing to keep.", reason="empty")
    if kind == Capture.Kind.MATTER:
        if matter is not None and matter.on_behalf_of_id != by_user.pk:
            raise CaptureError("Not your matter.", reason="matter")
        if matter is None and not matter_title.strip():
            raise CaptureError("Which matter?", reason="matter")
    with transaction.atomic():
        try:
            with transaction.atomic():
                capture = Capture.objects.create(
                    capture_id=key,
                    kind=kind,
                    files=len(files) + len(shared),
                    on_behalf_of=by_user,
                )
        except IntegrityError:
            return Capture.objects.get(on_behalf_of=by_user, capture_id=key), False
        result = _create(
            capture,
            by_user=by_user,
            text=text,
            link=link,
            files=files,
            shared=shared,
            due_on=due_on,
            people=people,
            matter=matter,
            matter_title=matter_title,
            typed=typed,
        )
        capture.result_urn = result
        capture.save(update_fields=["result_urn"])
        audit.record(
            action="orchestration.capture_submitted",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=capture.urn,
            details={"kind": kind, "files": capture.files, "link": bool(link)},
        )
    return capture, True


def _create(
    capture, *, by_user, text, link, files, shared, due_on, people, matter, matter_title, typed
):
    kind = capture.kind
    if kind == Capture.Kind.MATTER:
        if matter is None:
            matter = matters.create(matter_title, by_user=by_user)
        if files:
            matters.add_files(matter, files, by_user=by_user)
        for upload in shared:
            _process(upload, created=True, by_user=by_user, contexts=matter.contexts or [])
            matters.attach(matter, str(upload.urn), by_user=by_user)
        body = _lines(text, link=link, people=people, names=[])
        if body:
            matters.attach(matter, str(_note(body, by_user=by_user).urn), by_user=by_user)
        return str(matter.urn)
    uploads = [_store(f, by_user=by_user) for f in files]
    for upload in shared:
        _process(upload, created=True, by_user=by_user)
    names = [u.original_name for u in [*uploads, *shared]]
    if kind == Capture.Kind.TODO:
        body = _lines(text, link=link, people=people, names=names)
        try:
            # File names, links and people are not the person's words.
            own_words = typed and body.strip() == text.strip()
            todo = todos.capture(body[:TEXT_MAX], by_user=by_user, own_words=own_words)
        except todos.TodoError as exc:
            raise CaptureError("Task refused.", reason=exc.reason) from exc
        if due_on:
            todos.update(todo, {"due_on": due_on}, by_user=by_user)
        return str(todo.urn)
    body = _lines(text, link=link, people=people, names=names)
    if text or link:
        return str(_note(body, by_user=by_user).urn)
    return str((uploads or shared)[0].urn)


def path_of(urn: str) -> str:
    """Where the item of a capture is shown."""
    kind, _sep, pk = (urn or "").removeprefix("jeeves:").partition(":")
    if not pk.isdigit():
        return ""
    if kind == "todo":
        return reverse("web:todo", args=[int(pk)])
    if kind == "matter":
        return reverse("web:matter", args=[int(pk)])
    if kind == "upload":
        return reverse("web:source", args=[urn])
    return ""


def recent(user, limit: int = 5) -> list[dict]:
    return [
        {"capture": c, "path": path_of(c.result_urn)}
        for c in Capture.objects.filter(on_behalf_of=user)[:limit]
    ]
