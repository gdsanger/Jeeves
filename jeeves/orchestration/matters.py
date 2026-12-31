"""Matters ("Vorgänge"): one topic and everything that belongs to it (ADR 0065).

A matter holds mails, files, todos, Outline documents and references to business applications
by URN; nothing is copied, everything stays where it lives. This module is the only place that
writes matters (``jeeves.context.matters`` reads them):

- **Create and edit**: title, status (open, waiting, done), context labels and notes, only by
  the person (in the app or through the Jeeves MCP server).
- **Attach**: the person attaches a source (from its page, from the search on the matter, from
  a todo, through MCP) or a reference to another application (URN, title, https link).
- **Follow a mail** (code, no model): attaching a mail also attaches the other mails Jeeves has
  of the *same thread* and suggests earlier mails from the *same sender*. When a new mail
  arrives, it is attached to every open matter that already holds a mail of its thread and
  suggested to every open matter that holds a mail from its sender. A thread is unambiguous, a
  sender is not: someone writes about several topics, so that stays a suggestion the person
  accepts or dismisses. Mails from Christian's own mailboxes are never matched by sender. A
  dismissed suggestion or a removed item never comes back by itself.
- **Suggest by topic** (code, no model, ADR 0076): a new mail that no open matter holds yet is
  compared, once it is indexed, with the items of the open matters by embedding similarity
  (``check_topics``, a scheduled job). The closest matters above a threshold get it as a
  suggestion with the measured similarity; a topic is never attached by itself, because similar
  is not the same.
- **Suggest a file by topic** (ADR 0094): a file uploaded through the dock is compared the same
  way once it is read (``suggest_upload``), and offered in the dock next to the skills.
- **Files on the matter** (ADR 0084): the person uploads files right on the matter. Each one
  is stored and indexed like any other upload (``jeeves.storage.service.store``, the index job,
  the ``upload.received`` event) and attached at once; no skill is offered for it, because the
  person already said where it belongs. A file Jeeves already holds is only attached.
- **Agira project** (ADR 0084): the person picks the Agira project the matter is about from
  Agira's project list (read tool ``list_projects``); the pick is checked against that list and
  kept with its name. Skills read it in the ``<matter>`` section. It is not a target: where an
  issue goes is still decided by the rules.
- **Dated notes** (ADR 0147): a call or something done that left no mail or document. The
  person writes, edits and deletes them on the matter; they stand in the timeline at the date
  given and reach skills in the ``<matter>`` section.
- **Skills on the matter**: skills that declare ``suggest_for: [matter]`` are offered on the
  matter page; inputs are built here (the matter, a mail of the matter the person picks, the
  options a recommendation may choose from), never by a model. They read the matter in its own
  ``<matter>`` section. A skill writes nothing; its result stays at the matter (its runs carry
  the matter as origin), and a write such as a reply draft is a proposal (category C) like every
  other write.
- **Writing** (ADR 0108): a mail to anyone (sent after approval) or a letter as Word starts on
  the matter's "Schreiben" card, only through ``jeeves.orchestration.matter_writing``.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from datetime import time as clock

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import Mailbox, MailMessage
from jeeves.context import matters as reading
from jeeves.context import service as context
from jeeves.context.models import Matter, MatterItem, MatterNote, Source
from jeeves.skills.definition import SkillInvalid, load, valid_skills
from jeeves.skills.models import SkillRun
from jeeves.skills.sources import agira_project_list
from jeeves.storage import service as storage

from . import service, todos
from .models import Task

TITLE_MAX = 200
FILES_MAX = 10
NOTES_MAX = 8000
NOTE_MAX = 4000
HINT_MAX = 1000
LABELS_MAX = 10
RESULTS_SHOWN = 20
ADVICE_OPTIONS_MAX = 3

# Skills started from the matter's "Schreiben" card (ADR 0108); not offered under "Was tun?".
WRITING_LABELS = {"matter-mail": "Mail schreiben", "matter-letter": "Brief schreiben"}

# Every option a recommendation on a matter may choose from: key -> (label, description).
# Which of them a matter offers is decided by ``advice_options``; the model never adds one.
OPTIONS = {
    "summary": ("Stand zusammenfassen", "Den aktuellen Stand aus allen Elementen zusammenfassen."),
    "reply": (
        "Antwort mit Kontext entwerfen",
        "Auf eine Mail des Vorgangs antworten, mit allem, was am Vorgang hängt.",
    ),
    "write": (
        "Mail oder Brief schreiben",
        "Jemandem zum Vorgang schreiben: eine Mail, die nach Freigabe gesendet wird, oder einen "
        "Brief als Word.",
    ),
    "todo": ("Aufgabe anlegen", "Eine Aufgabe zum Vorgang anlegen und qualifizieren lassen."),
    "waiting": ("Auf Antwort warten", "Den Vorgang auf „Wartet“ setzen, bis sich etwas tut."),
    "close": ("Abschließen", "Der Vorgang ist erledigt."),
    "nothing": ("Nichts tun", "Im Moment ist nichts zu tun."),
}


class MatterError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _title(value: str) -> str:
    title = " ".join((value or "").split())[:TITLE_MAX]
    if not title:
        raise MatterError("A matter needs a title.", reason="title")
    return title


def _labels(values) -> list[str]:
    labels = []
    for value in values or []:
        label = " ".join(str(value).split()).lower()[:40]
        if label and label not in labels:
            labels.append(label)
    return labels[:LABELS_MAX]


def _record(action: str, matter: Matter, *, by_user=None, details: dict | None = None) -> None:
    audit.record(
        action=f"orchestration.{action}",
        on_behalf_of=matter.on_behalf_of,
        actor_user=by_user,
        object_urn=matter.urn,
        contexts=list(matter.contexts or []),
        details=details or {},
    )


def get(pk: int, user) -> Matter | None:
    return Matter.objects.filter(pk=pk, on_behalf_of=user).first()


# Creating and editing --------------------------------------------------------------------


def create(title: str, *, by_user, notes: str = "", contexts=(), first_urn: str = "") -> Matter:
    """A new open matter; with ``first_urn`` the source it was started from is attached."""
    with transaction.atomic():
        matter = Matter.objects.create(
            title=_title(title),
            notes=(notes or "").strip()[:NOTES_MAX],
            contexts=_labels(contexts),
            on_behalf_of=by_user,
        )
        _record("matter_created", matter, by_user=by_user)
        if first_urn:
            attach(matter, first_urn, by_user=by_user)
    return matter


def update(matter: Matter, *, by_user, title=None, notes=None, contexts=None) -> Matter:
    with transaction.atomic():
        matter = Matter.objects.select_for_update().get(pk=matter.pk)
        changed = []
        if title is not None:
            matter.title = _title(title)
            changed.append("title")
        if notes is not None:
            matter.notes = (notes or "").strip()[:NOTES_MAX]
            changed.append("notes")
        if contexts is not None:
            matter.contexts = _labels(contexts)
            changed.append("contexts")
        matter.save()
        _record("matter_edited", matter, by_user=by_user, details={"fields": changed})
    return matter


def set_status(matter: Matter, status: str, *, by_user) -> Matter:
    if status not in Matter.Status.values:
        raise MatterError("Unknown status.", reason="status")
    with transaction.atomic():
        matter = Matter.objects.select_for_update().get(pk=matter.pk)
        matter.status = status
        matter.closed_at = timezone.now() if status == Matter.Status.DONE else None
        matter.save()
        _record("matter_status_set", matter, by_user=by_user, details={"status": status})
    return matter


# Items ------------------------------------------------------------------------------------


def _parse(urn: str) -> str:
    urn = (urn or "").strip()
    if reading.parse(urn) is None:
        raise MatterError("Invalid URN.", reason="urn")
    return urn


def _put(matter: Matter, urn: str, *, state: str, via: str, title: str = "", url: str = ""):
    """Create the item or, for a person's attach, attach it again. Returns ``(item, changed)``.

    Automatic rules (``thread``, ``sender``, ``topic``) never touch an item that exists in any
    state: a dismissed suggestion or a removed item stays so."""
    info = reading.describe(urn, title=title)
    item = MatterItem.objects.select_for_update().filter(matter=matter, urn=urn).first()
    if item is None:
        item = MatterItem.objects.create(
            matter=matter,
            urn=urn,
            kind=info.kind,
            title="" if info.known else title[:300],
            url=url if not info.known else "",
            state=state,
            via=via,
            occurred_at=info.occurred_at or timezone.now(),
            decided_at=timezone.now() if state == MatterItem.State.ATTACHED else None,
        )
        return item, True
    if via in (MatterItem.Via.THREAD, MatterItem.Via.SENDER, MatterItem.Via.TOPIC):
        return item, False
    if item.state == MatterItem.State.ATTACHED:
        return item, False
    item.state, item.via, item.decided_at = state, via, timezone.now()
    if not info.known:
        item.title, item.url = title[:300] or item.title, url or item.url
    item.save()
    return item, True


def _own_addresses() -> set[str]:
    return {a.lower() for a in Mailbox.objects.values_list("address", flat=True) if a}


def _follow_mail(matter: Matter, mail: MailMessage) -> tuple[int, int]:
    """Attach the mail's thread, suggest earlier mails from its sender (code rules above)."""
    attached = suggested = 0
    if mail.conversation_id:
        siblings = MailMessage.objects.filter(conversation_id=mail.conversation_id).exclude(
            pk=mail.pk
        )
        for sibling in siblings:
            _, changed = _put(
                matter, str(sibling.urn), state=MatterItem.State.ATTACHED, via="thread"
            )
            attached += changed
    sender = (mail.sender or "").strip().lower()
    if sender and sender not in _own_addresses():
        earlier = (
            MailMessage.objects.filter(sender__iexact=sender)
            .exclude(pk=mail.pk)
            .order_by("-received_at")[: settings.JEEVES_MATTER_SENDER_SUGGESTIONS]
        )
        for other in earlier:
            _, changed = _put(
                matter, str(other.urn), state=MatterItem.State.SUGGESTED, via="sender"
            )
            suggested += changed
    return attached, suggested


def attach(
    matter: Matter, urn: str, *, by_user, title: str = "", url: str = "", via: str = "person"
) -> MatterItem:
    """The person attaches a source Jeeves knows, or a reference to another application (then
    with a title and optionally an https link). A mail brings its thread along and suggests
    earlier mails from its sender."""
    urn = _parse(urn)
    info = reading.describe(urn, title=title)
    if not info.known:
        title = " ".join((title or "").split())[:300]
        if not title:
            raise MatterError("A reference needs a title.", reason="reference_title")
        url = (url or "").strip()
        if url:
            try:
                URLValidator(schemes=["https"])(url)
            except ValidationError as exc:
                raise MatterError("Only https links.", reason="url") from exc
    with transaction.atomic():
        matter = Matter.objects.select_for_update().get(pk=matter.pk)
        item, changed = _put(
            matter, urn, state=MatterItem.State.ATTACHED, via=via, title=title, url=url
        )
        followed = (0, 0)
        if info.kind == "mail":
            mail = reading.mail_of(urn)
            if mail is not None:
                followed = _follow_mail(matter, mail)
        Matter.objects.filter(pk=matter.pk).update(updated_at=timezone.now())
        if changed:
            _record(
                "matter_item_attached",
                matter,
                by_user=by_user,
                details={
                    "urn": urn,
                    "via": via,
                    "thread": followed[0],
                    "suggested": followed[1],
                },
            )
    return item


def attach_many(matter: Matter, urns: list[str], *, by_user) -> int:
    count = 0
    for urn in urns:
        attach(matter, urn, by_user=by_user)
        count += 1
    return count


def add_files(matter: Matter, files, *, by_user) -> dict:
    """Store, index and attach files the person uploads on the matter. Returns what happened:
    ``added`` (new to Jeeves), ``known`` (Jeeves held them already, now attached), ``removed``
    (attached, but the person once removed them from the context; they stay out of it until
    restored on the source page) and ``refused`` as ``(name, reason)``."""
    outcome = {"added": [], "known": [], "removed": [], "refused": []}
    for uploaded in list(files)[:FILES_MAX]:
        name = (getattr(uploaded, "name", "") or "datei").rsplit("/", 1)[-1]
        try:
            upload, created = storage.store(uploaded, uploaded_by=by_user)
        except storage.UploadRejected as exc:
            outcome["refused"].append((name, exc.reason))
            continue
        urn = str(upload.urn)
        source = Source.objects.filter(urn=urn).first()
        if source is not None and source.status == Source.Status.REMOVED:
            outcome["removed"].append(upload.original_name)
        else:
            service.index_upload(upload)
            outcome["added" if created else "known"].append(upload.original_name)
        if created:
            service.accept_event(
                source="upload",
                external_id=f"{upload.sha256}:{timezone.now().isoformat()}",
                type="upload.received",
                on_behalf_of=by_user,
                object_urn=urn,
                payload={
                    "filename": upload.original_name,
                    "content_type": upload.content_type,
                    "matter": str(matter.urn),
                },
                contexts=list(matter.contexts or []),
            )
        attach(matter, urn, by_user=by_user)
    return outcome


def agira_projects(by_user) -> list[dict] | str:
    """Agira's projects to pick from, or a German reason why there are none."""
    return agira_project_list(by_user)


def set_agira_project(matter: Matter, project_id: int | None, *, by_user) -> Matter:
    """Set the matter's Agira project (checked against Agira's list) or clear it (``None``)."""
    name = ""
    if project_id is not None:
        projects = agira_project_list(by_user)
        if isinstance(projects, str):
            raise MatterError(f"Agira projects {projects}.", reason="agira_unavailable")
        found = next((p for p in projects if p["id"] == project_id), None)
        if found is None:
            raise MatterError("Unknown Agira project.", reason="agira_project")
        name = found["name"]
    with transaction.atomic():
        matter = Matter.objects.select_for_update().get(pk=matter.pk)
        if matter.agira_project == project_id and matter.agira_project_name == name:
            return matter
        matter.agira_project, matter.agira_project_name = project_id, name
        matter.save(update_fields=["agira_project", "agira_project_name", "updated_at"])
        _record(
            "matter_agira_project_set",
            matter,
            by_user=by_user,
            details={"agira_project": project_id},
        )
    return matter


# Dated notes (ADR 0147) -------------------------------------------------------------------


def _note_fields(kind: str, text: str, day: date, at: clock | None, written_at: datetime) -> dict:
    text = (text or "").strip()[:NOTE_MAX]
    if not text:
        raise MatterError("A note needs a text.", reason="note_text")
    if kind not in MatterNote.Kind.values:
        raise MatterError("Unknown kind.", reason="note_kind")
    # Without a time the clock of writing only orders the notes of one day.
    moment = at if at is not None else timezone.localtime(written_at).time()
    return {
        "kind": kind,
        "text": text,
        "occurred_at": timezone.make_aware(datetime.combine(day, moment)),
        "has_time": at is not None,
    }


def _note(matter: Matter, note_id: int) -> MatterNote:
    note = MatterNote.objects.select_for_update().filter(matter=matter, pk=note_id).first()
    if note is None:
        raise MatterError("Unknown note.", reason="note")
    return note


def _note_changed(action: str, matter: Matter, note_id: int, *, by_user) -> None:
    Matter.objects.filter(pk=matter.pk).update(updated_at=timezone.now())
    _record(action, matter, by_user=by_user, details={"note": note_id})


def add_note(
    matter: Matter, text: str, *, day: date, at: clock | None = None, kind: str = "note", by_user
) -> MatterNote:
    """The person notes a call or something done, on the day (and time) it happened."""
    fields = _note_fields(kind, text, day, at, timezone.now())
    with transaction.atomic():
        note = MatterNote.objects.create(matter=matter, **fields)
        _note_changed("matter_note_added", matter, note.pk, by_user=by_user)
    return note


def edit_note(
    matter: Matter, note_id: int, text: str, *, day: date, at: clock | None, kind: str, by_user
) -> MatterNote:
    with transaction.atomic():
        note = _note(matter, note_id)
        for name, value in _note_fields(kind, text, day, at, note.created_at).items():
            setattr(note, name, value)
        note.save()
        _note_changed("matter_note_edited", matter, note.pk, by_user=by_user)
    return note


def delete_note(matter: Matter, note_id: int, *, by_user) -> None:
    with transaction.atomic():
        _note(matter, note_id).delete()
        _note_changed("matter_note_deleted", matter, note_id, by_user=by_user)


def notes(matter: Matter) -> list[MatterNote]:
    """The matter's dated notes, newest first."""
    return list(matter.dated_notes.all())


def note_rows(matter: Matter) -> list[dict]:
    """The dated notes for the chat and the MCP server; a note without a time gives its day."""
    return [
        {
            "kind": n.kind,
            "date": (
                timezone.localtime(n.occurred_at).isoformat()
                if n.has_time
                else timezone.localdate(n.occurred_at).isoformat()
            ),
            "text": n.text,
        }
        for n in notes(matter)
    ]


def _item(matter: Matter, item_id: int) -> MatterItem:
    item = MatterItem.objects.select_for_update().filter(matter=matter, pk=item_id).first()
    if item is None:
        raise MatterError("Unknown item.", reason="item")
    return item


def detach(matter: Matter, item_id: int, *, by_user) -> None:
    """Take an item off the matter. It stays dismissed, so no rule attaches it again."""
    with transaction.atomic():
        item = _item(matter, item_id)
        item.state, item.decided_at = MatterItem.State.DISMISSED, timezone.now()
        item.save(update_fields=["state", "decided_at"])
        _record("matter_item_removed", matter, by_user=by_user, details={"urn": item.urn})


def decide(matter: Matter, item_id: int, *, accept: bool, by_user) -> MatterItem:
    """Accept or dismiss a suggested item."""
    with transaction.atomic():
        item = _item(matter, item_id)
        if item.state != MatterItem.State.SUGGESTED:
            raise MatterError("Not a suggestion.", reason="not_suggested")
        item.state = MatterItem.State.ATTACHED if accept else MatterItem.State.DISMISSED
        item.decided_at = timezone.now()
        item.save(update_fields=["state", "decided_at"])
        _record(
            "matter_suggestion_accepted" if accept else "matter_suggestion_dismissed",
            matter,
            by_user=by_user,
            details={"urn": item.urn, "via": item.via},
        )
    if accept and item.kind == "mail":
        attach(matter, item.urn, by_user=by_user, via=item.via)
    return item


def mail_arrived(mail: MailMessage) -> tuple[int, int]:
    """A new mail: attach it to open matters holding a mail of its thread, suggest it to open
    matters holding a mail from its sender. Code only, no model. Returns (attached, suggested)."""
    urn = str(mail.urn)
    attached = suggested = 0
    by_thread: set[int] = set()
    if mail.conversation_id:
        thread = [
            str(m.urn)
            for m in MailMessage.objects.filter(conversation_id=mail.conversation_id).exclude(
                pk=mail.pk
            )
        ]
        for matter in _open_with(thread):
            with transaction.atomic():
                _, changed = _put(matter, urn, state=MatterItem.State.ATTACHED, via="thread")
            by_thread.add(matter.pk)
            if changed:
                attached += 1
                Matter.objects.filter(pk=matter.pk).update(updated_at=timezone.now())
                _record("matter_item_attached", matter, details={"urn": urn, "via": "thread"})
    sender = (mail.sender or "").strip().lower()
    if sender and sender not in _own_addresses():
        others = [
            str(m.urn)
            for m in MailMessage.objects.filter(sender__iexact=sender).exclude(pk=mail.pk)
        ]
        for matter in _open_with(others):
            if matter.pk in by_thread:
                continue
            with transaction.atomic():
                _, changed = _put(matter, urn, state=MatterItem.State.SUGGESTED, via="sender")
            if changed:
                suggested += 1
                _record("matter_item_suggested", matter, details={"urn": urn, "via": "sender"})
    return attached, suggested


def _open_with(urns: list[str]):
    if not urns:
        return Matter.objects.none()
    return Matter.objects.filter(
        status__in=Matter.OPEN,
        items__urn__in=urns,
        items__state=MatterItem.State.ATTACHED,
    ).distinct()


# Topic ------------------------------------------------------------------------------------


def _topic_text(mail: MailMessage) -> str:
    """Subject and the start of the body: the header lines of the indexed text (Von, An, Datum)
    are the same in every mail and would make any two mails look alike."""
    text = context.text_for(str(mail.urn), max_chars=settings.JEEVES_MATTER_TOPIC_TEXT_CHARS * 2)
    _, _, body = text.partition("\n\n")
    body = " ".join(body.split())[: settings.JEEVES_MATTER_TOPIC_TEXT_CHARS]
    return f"{mail.subject or ''}\n\n{body}".strip()


def _topic_candidates() -> dict[int, tuple[Matter, list[str]]]:
    """Open matters with the sources a comparison covers (items and their mails' attachments)."""
    candidates = {}
    for matter in Matter.objects.filter(status__in=Matter.OPEN):
        urns = reading.source_urns(matter)
        if urns:
            candidates[matter.pk] = (matter, urns)
    return candidates


def _suggest_by_topic(mail: MailMessage, candidates: dict) -> int | None:
    """Suggest one mail to its closest open matters. ``None`` if the embedding host is down."""
    return _suggest_source(str(mail.urn), _topic_text(mail), candidates)


def suggest_upload(upload) -> int:
    """Suggest a file uploaded through the dock to its closest open matters (ADR 0094), the
    same way as a new mail (ADR 0076): once, after the file is read, by embedding similarity,
    only a suggestion. The dock and the "Vorgänge" card offer it with one click. A file
    uploaded on a matter is already attached and is skipped."""
    urn = str(upload.urn)
    text = context.text_for(urn, max_chars=settings.JEEVES_MATTER_TOPIC_TEXT_CHARS)
    text = " ".join(text.split())
    if not text:
        return 0
    candidates = _topic_candidates()
    if not candidates:
        return 0
    return _suggest_source(urn, f"{upload.original_name}\n\n{text}", candidates) or 0


def upload_suggestions(urns) -> list[MatterItem]:
    """Open matter suggestions for these uploads, closest first (for the dock)."""
    return list(
        MatterItem.objects.filter(
            urn__in=list(urns),
            state=MatterItem.State.SUGGESTED,
            matter__status__in=Matter.OPEN,
        )
        .select_related("matter")
        .order_by("-similarity", "pk")
    )


def _suggest_source(urn: str, topic: str, candidates: dict) -> int | None:
    source = Source.objects.filter(urn=urn).first()
    if source is None or source.status not in (Source.Status.INDEXED, Source.Status.KEYWORDS_ONLY):
        return 0  # hidden as noise, removed or without text: nothing to suggest
    known = set(MatterItem.objects.filter(urn=urn).values_list("matter_id", "state"))
    if any(state == MatterItem.State.ATTACHED for _, state in known):
        return 0  # its thread already found its matter (ADR 0065)
    held = {matter_id for matter_id, _ in known}
    open_ones = {pk: c for pk, c in candidates.items() if pk not in held}
    if not open_ones:
        return 0
    measured = context.similarity_to(
        topic,
        list({u for _, urns in open_ones.values() for u in urns if u != urn}),
    )
    if measured is None:
        return None
    scored = []
    for matter, urns in open_ones.values():
        best = max((measured.get(u, 0.0) for u in urns if u != urn), default=0.0)
        if best >= settings.JEEVES_MATTER_TOPIC_MIN_SIMILARITY:
            scored.append((best, matter))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    suggested = 0
    for best, matter in scored[: settings.JEEVES_MATTER_TOPIC_SUGGESTIONS]:
        with transaction.atomic():
            item, changed = _put(matter, urn, state=MatterItem.State.SUGGESTED, via="topic")
            if not changed:
                continue
            item.similarity = round(best, 4)
            item.save(update_fields=["similarity"])
        suggested += 1
        _record(
            "matter_item_suggested",
            matter,
            details={"urn": urn, "via": "topic", "similarity": round(best, 3)},
        )
    return suggested


def percent(item: MatterItem) -> int | None:
    """A topic suggestion's similarity as the relevance the search shows (ADR 0064)."""
    if item.similarity is None:
        return None
    return context.relevance(item.similarity, keyword=False, exact=False)


def check_topics(budget_seconds: float | None = None) -> int:
    """Compare newly arrived mails with the open matters by topic (scheduled, ADR 0076).

    A mail is checked once, after ``JEEVES_MATTER_TOPIC_DELAY_MINUTES`` (so the triage can hide
    it as noise first) and only within ``JEEVES_MATTER_TOPIC_DAYS`` of its arrival, so older mail
    is never suggested. Stops when the time budget is spent or the embedding host is down; the
    next run continues. Returns the number of suggestions made."""
    budget = (
        settings.JEEVES_MATTER_TOPIC_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    )
    deadline = time.monotonic() + budget
    now = timezone.now()
    pending = MailMessage.objects.filter(
        status=MailMessage.Status.INGESTED,
        topic_checked_at__isnull=True,
        received_at__gte=now - timedelta(days=settings.JEEVES_MATTER_TOPIC_DAYS),
        updated_at__lte=now - timedelta(minutes=settings.JEEVES_MATTER_TOPIC_DELAY_MINUTES),
    ).order_by("received_at", "pk")
    candidates = None
    suggested = 0
    for mail in pending[: settings.JEEVES_MATTER_TOPIC_BATCH]:
        if time.monotonic() >= deadline:
            break
        if candidates is None:
            candidates = _topic_candidates()
        result = _suggest_by_topic(mail, candidates) if candidates else 0
        if result is None:
            break  # embedding host down: leave the mail unchecked for the next run
        suggested += result
        MailMessage.objects.filter(pk=mail.pk).update(topic_checked_at=timezone.now())
    return suggested


def board(user, *, days: int | None = None, limit: int = 5) -> dict:
    """What the dashboard shows about matters (ADR 0076): open suggestions to decide with one
    click and mails attached by their thread recently. Never counts towards "Braucht dich"."""
    days = settings.JEEVES_MATTER_BOARD_DAYS if days is None else days
    since = timezone.now() - timedelta(days=days)
    hidden = Source.objects.filter(
        status__in=[Source.Status.EXCLUDED, Source.Status.REMOVED]
    ).values("urn")
    base = MatterItem.objects.filter(
        matter__on_behalf_of=user, matter__status__in=Matter.OPEN
    ).exclude(urn__in=hidden)
    suggested_qs = base.filter(state=MatterItem.State.SUGGESTED).order_by("-added_at", "-pk")
    attached_qs = base.filter(
        state=MatterItem.State.ATTACHED, via=MatterItem.Via.THREAD, added_at__gte=since
    ).order_by("-added_at", "-pk")

    def row(item):
        info = reading.describe(item.urn, title=item.title)
        return {"item": item, "matter": item.matter, "info": info, "percent": percent(item)}

    suggested = [row(i) for i in suggested_qs.select_related("matter")[:limit]]
    attached = [row(i) for i in attached_qs.select_related("matter")[:limit]]
    return {
        "suggested": suggested,
        "suggested_count": suggested_qs.count(),
        "attached": attached,
        "days": days,
    }


# Reading for the app ----------------------------------------------------------------------


def rows(matter: Matter, state: str = MatterItem.State.ATTACHED) -> list[dict]:
    """Items in ``state`` with what they are now, newest first."""
    result = []
    for item in matter.items.filter(state=state):
        info = reading.describe(item.urn, title=item.title)
        result.append(
            {
                "item": item,
                "info": info,
                "at": info.occurred_at or item.occurred_at,
                "date_only": info.date_only,
                "percent": percent(item),
            }
        )
    result.sort(key=lambda r: r["at"] or r["item"].added_at, reverse=True)
    return result


def mails(matter: Matter) -> list[dict]:
    """The matter's mails, newest first (for the reply's mail choice)."""
    return [r for r in rows(matter) if r["info"].kind == "mail" and r["info"].known]


def files(matter: Matter) -> list[dict]:
    """The matter's files still in the context, last uploaded first whatever date the document
    carries (for a skill on one file, such as the conversation analysis, ADR 0103)."""
    found = [
        r
        for r in rows(matter)
        if r["info"].kind == "upload" and r["info"].known and not r["info"].removed
    ]
    return sorted(found, key=lambda r: r["info"].stored_at, reverse=True)


def overview(user, *, done: bool = False) -> list[dict]:
    """Matters with their counts, open ones (or done ones) most recently changed first."""
    qs = Matter.objects.filter(on_behalf_of=user)
    qs = qs.filter(status=Matter.Status.DONE) if done else qs.filter(status__in=Matter.OPEN)
    result = []
    for matter in qs:
        items = list(matter.items.values_list("state", "kind"))
        attached = [k for s, k in items if s == MatterItem.State.ATTACHED]
        result.append(
            {
                "matter": matter,
                "count": len(attached),
                "kinds": {k: attached.count(k) for k in dict.fromkeys(attached)},
                "suggested": sum(1 for s, _ in items if s == MatterItem.State.SUGGESTED),
            }
        )
    return result


def open_matters(user):
    return Matter.objects.filter(on_behalf_of=user, status__in=Matter.OPEN)


def suggestion_count(user) -> int:
    return MatterItem.objects.filter(
        matter__on_behalf_of=user,
        matter__status__in=Matter.OPEN,
        state=MatterItem.State.SUGGESTED,
    ).count()


# Skills on the matter ---------------------------------------------------------------------


def candidates() -> list:
    """Skills offered on a matter, from their declarations (``suggest_for: [matter]``)."""
    return sorted(
        (s for s in valid_skills() if "matter" in s.suggest_for), key=lambda s: s.label.lower()
    )


def advice_options(matter: Matter) -> list[str]:
    keys = ["summary", "reply", "write", "todo", "waiting", "close", "nothing"]
    if not mails(matter):
        keys.remove("reply")
    if matter.status == Matter.Status.WAITING:
        keys.remove("waiting")
    return keys


def _properties(skill) -> dict:
    return (skill.input_schema or {}).get("properties") or {}


def needs_mail(skill) -> bool:
    return "mail_urn" in ((skill.input_schema or {}).get("required") or [])


def needs_file(skill) -> bool:
    return "upload_urn" in ((skill.input_schema or {}).get("required") or [])


def skill_inputs(
    matter: Matter, skill, *, mail_urn: str = "", upload_urn: str = "", hint: str = ""
) -> dict:
    """Inputs for a matter skill, built by code: the matter, its title, a mail of the matter
    (the person's pick or the newest), a file of the matter (the person's pick or the newest,
    with its stored name), the options for a recommendation and a hint."""
    properties = _properties(skill)
    inputs = {"matter_urn": str(matter.urn)}
    if "title" in properties:
        inputs["title"] = matter.title[:300]
    if "mail_urn" in properties:
        mail_urns = [r["item"].urn for r in mails(matter)]
        if mail_urn:
            if mail_urn not in mail_urns:
                raise MatterError("The mail is not part of the matter.", reason="mail")
            inputs["mail_urn"] = mail_urn
        elif needs_mail(skill):
            if not mail_urns:
                raise MatterError("The matter has no mail.", reason="no_mail")
            inputs["mail_urn"] = mail_urns[0]
    if "upload_urn" in properties:
        file_rows = files(matter)
        chosen = None
        if upload_urn:
            chosen = next((r for r in file_rows if r["item"].urn == upload_urn), None)
            if chosen is None:
                raise MatterError("The file is not part of the matter.", reason="file")
        elif needs_file(skill):
            if not file_rows:
                raise MatterError("The matter has no file.", reason="no_file")
            chosen = file_rows[0]
        if chosen is not None:
            inputs["upload_urn"] = chosen["item"].urn
            if "filename" in properties:
                inputs["filename"] = str(chosen["info"].title)[:255]
    if "options" in properties:
        inputs["options"] = [
            {"key": k, "label": OPTIONS[k][0], "description": OPTIONS[k][1]}
            for k in advice_options(matter)
        ]
    hint = (hint or "").strip()
    if hint and "hint" in properties:
        inputs["hint"] = hint[:HINT_MAX]
    return inputs


def start_skill(
    matter: Matter, name: str, *, by_user, mail_urn: str = "", upload_urn: str = "", hint: str = ""
) -> Task:
    """Start a skill offered on matters. Only declared skills; one run per skill at a time."""
    try:
        skill = load(name)
    except SkillInvalid as exc:
        raise MatterError("Unknown skill.", reason="skill") from exc
    if "matter" not in skill.suggest_for:
        raise MatterError("Not offered for matters.", reason="skill")
    inputs = skill_inputs(matter, skill, mail_urn=mail_urn, upload_urn=upload_urn, hint=hint)
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.SKILL, name=name, origin_urn=str(matter.urn), status__in=Task.OPEN
        ).exists():
            raise MatterError("This already runs for the matter.", reason="running")
        task = service.submit(
            Task.Kind.SKILL,
            name,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            contexts=list(matter.contexts or []),
        )
        _record(
            "matter_skill_requested",
            matter,
            by_user=by_user,
            details={"skill": name, "task": str(task.urn)},
        )
    return task


def _proposals(runs) -> dict:
    ids = []
    for run in runs:
        parsed = reading.parse(run.proposal_urn) if run.proposal_urn else None
        if parsed is not None and parsed.id.isdigit():
            ids.append(int(parsed.id))
    return {str(p.urn): p for p in Proposal.objects.filter(pk__in=ids)}


def results(matter: Matter, limit: int = RESULTS_SHOWN) -> list[dict]:
    """What skills did on this matter, newest first: task, run, proposal and the result's
    parts the page shows (summary, open points, options, text)."""
    tasks = list(
        Task.objects.filter(origin_urn=str(matter.urn), kind=Task.Kind.SKILL).order_by(
            "-created_at"
        )[:limit]
    )
    runs = {
        r.task_urn: r for r in SkillRun.objects.filter(task_urn__in=[str(t.urn) for t in tasks])
    }
    proposals = _proposals(runs.values())
    labels = {s.name: s.label for s in candidates()}
    labels.update(WRITING_LABELS)
    offered = advice_options(matter)
    rows_ = []
    for task in tasks:
        run = runs.get(str(task.urn))
        result = run.result if run is not None and isinstance(run.result, dict) else {}
        options = []
        for entry in result.get("options") or []:
            key = entry.get("key") if isinstance(entry, dict) else None
            if key in offered and key not in [o["key"] for o in options]:
                options.append(
                    {
                        "key": key,
                        "label": OPTIONS[key][0],
                        "reason": str(entry.get("reason") or "")[:200],
                    }
                )
            if len(options) >= ADVICE_OPTIONS_MAX:
                break
        rows_.append(
            {
                "task": task,
                "run": run,
                "label": labels.get(task.name, task.name),
                "at": (run.started_at if run else None) or task.created_at,
                "proposal": proposals.get(run.proposal_urn) if run and run.proposal_urn else None,
                "summary": str(result.get("summary") or ""),
                "open_points": [str(p) for p in result.get("open_points") or [] if p][:10],
                "options": options,
                "text": str(result.get("text") or ""),
                # A mail or letter written on the matter (ADR 0108).
                "subject": str(result.get("subject") or ""),
                "recipient": str(result.get("recipient") or ""),
                "letter": task.name == "matter-letter",
                "mail_problem": (
                    run.error_type.removeprefix("mail_")
                    if run is not None and run.error_type.startswith("mail_")
                    else ""
                ),
            }
        )
    return rows_


def latest_summary(matter: Matter, results_: list[dict]) -> dict | None:
    """The newest successful result with a summary (the matter's current "Stand"), and how many
    items and dated notes were added after it."""
    for row in results_:
        run = row["run"]
        if run is not None and run.status == SkillRun.Status.OK and row["summary"]:
            newer = reading.attached(matter).filter(decided_at__gt=row["at"]).count()
            newer += matter.dated_notes.filter(created_at__gt=row["at"]).count()
            return {**row, "newer": newer}
    return None


def timeline(item_rows: list[dict], results_: list[dict], notes_=()) -> list[dict]:
    """Items, skill results and dated notes in one list, newest first."""
    entries = [{"type": "item", "at": r["at"], **r} for r in item_rows]
    entries += [{"type": "result", **r} for r in results_ if r["run"] is not None]
    entries += [
        {"type": "note", "at": n.occurred_at, "date_only": not n.has_time, "note": n}
        for n in notes_
    ]
    entries.sort(key=lambda e: e["at"] or timezone.now(), reverse=True)
    return entries


def to_todo(matter: Matter, *, by_user):
    """A todo about the matter, attached to it; the qualification finds the matter's sources."""
    text = f"{matter.title}\n\nVorgang: {matter.urn}"
    todo = todos.capture(text, by_user=by_user)
    attach(matter, str(todo.urn), by_user=by_user)
    return todo
