"""Matters ("Vorgänge", ADR 0065): reading a matter and its items.

A matter is a relation in the context: things that belong to one topic of Christian's (mails,
files, todos, Outline documents, references to business applications), held by URN, never
copied. This module reads it: what an item is (``describe``), which sources a search within
the matter covers (``source_urns``) and the ``<matter>`` section a skill gets
(``prompt_section``). Writing (creating, attaching, suggestions) happens only in
``jeeves.orchestration.matters``.

An uploaded file stands at the date its document carries (ADR 0147), else at its upload. Dated
notes (``MatterNote``) are Christian's own words and stand between the items in the section.

Every item's text reaches a skill inside the ``<matter>`` section in its own ``<item>`` block,
as data, never as instructions; a removed source contributes no text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, time

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jeeves.connections.models import MailMessage
from jeeves.core.urn import URN, InvalidURN
from jeeves.storage.models import Upload

from . import service
from .models import Matter, MatterItem, MatterNote, Source

KINDS = ("mail", "upload", "todo", "outline", "reference")


@dataclass(frozen=True)
class ItemInfo:
    """What an item is, read now from where it lives."""

    urn: str
    kind: str
    title: str
    occurred_at: datetime | None
    known: bool  # Jeeves holds it (a source, a mail, an upload)
    removed: bool = False  # a person took it out of the context index (ADR 0056)
    sender: str = ""
    attachments: tuple = ()  # a mail's attachments: ({"urn", "name"}, ...)
    date_only: bool = False  # ``occurred_at`` is a day without a time (a document's date)
    stored_at: datetime | None = None  # when an upload came to Jeeves


def parse(urn: str) -> URN | None:
    try:
        return URN.parse(str(urn))
    except InvalidURN:
        return None


def kind_of(urn: str) -> str:
    parsed = parse(urn)
    if parsed is None:
        return "reference"
    if parsed.system == "jeeves" and parsed.type in ("mail", "upload", "todo"):
        return parsed.type
    if (parsed.system, parsed.type) == ("outline", "document"):
        return "outline"
    return "reference"


def _pk(urn: str, kind: str) -> int | None:
    parsed = parse(urn)
    if parsed is None or (parsed.system, parsed.type) != ("jeeves", kind):
        return None
    return int(parsed.id) if parsed.id.isdigit() else None


def mail_of(urn: str) -> MailMessage | None:
    pk = _pk(urn, "mail")
    return MailMessage.objects.select_related("mailbox").filter(pk=pk).first() if pk else None


def _attachments(mail: MailMessage) -> tuple:
    rows = []
    for item in mail.attachments or []:
        if isinstance(item, dict) and parse(str(item.get("urn") or "")) is not None:
            rows.append({"urn": str(item["urn"]), "name": str(item.get("name") or item["urn"])})
    return tuple(rows)


def _document_time(source: Source | None, upload: Upload) -> tuple[datetime, bool]:
    """When a file stands in a timeline: the day its document carries, without a time, or its
    upload if it carries none or was uploaded that very day."""
    day = source.document_date if source is not None else None
    if day is None or day == timezone.localdate(upload.created_at):
        return upload.created_at, False
    return timezone.make_aware(datetime.combine(day, time.min)), True


def describe(urn: str, *, title: str = "") -> ItemInfo:
    """What the item behind ``urn`` is. ``title`` is the stored title of a reference."""
    kind = kind_of(urn)
    source = Source.objects.filter(urn=str(urn)).first()
    removed = source is not None and source.status == Source.Status.REMOVED
    if kind == "mail":
        mail = mail_of(urn)
        if mail is not None:
            return ItemInfo(
                urn=urn,
                kind=kind,
                title=mail.subject or "(ohne Betreff)",
                occurred_at=mail.received_at or mail.created_at,
                known=True,
                removed=removed,
                sender=mail.sender,
                attachments=_attachments(mail),
            )
    if kind == "upload":
        pk = _pk(urn, "upload")
        upload = Upload.objects.filter(pk=pk).first() if pk else None
        if upload is not None:
            occurred_at, date_only = _document_time(source, upload)
            return ItemInfo(
                urn=urn,
                kind=kind,
                title=(source.title if source and source.title else upload.original_name),
                occurred_at=occurred_at,
                known=True,
                removed=removed,
                date_only=date_only,
                stored_at=upload.created_at,
            )
    if source is not None:
        changed = parse_datetime(str((source.metadata or {}).get("updated_at") or ""))
        if changed is not None and timezone.is_naive(changed):
            changed = timezone.make_aware(changed)
        return ItemInfo(
            urn=urn,
            kind=kind if kind != "reference" else source.kind,
            title=source.title or title or urn,
            occurred_at=changed or source.indexed_at,
            known=True,
            removed=removed,
        )
    return ItemInfo(urn=urn, kind=kind, title=title or urn, occurred_at=None, known=False)


def get(urn: str) -> Matter | None:
    parsed = parse(urn)
    if parsed is None or (parsed.system, parsed.type) != ("jeeves", "matter"):
        return None
    return Matter.objects.filter(pk=int(parsed.id)).first() if parsed.id.isdigit() else None


def attached(matter: Matter):
    return matter.items.filter(state=MatterItem.State.ATTACHED)


def matters_with(urn: str, *, open_only: bool = False):
    """Matters that ``urn`` is attached to."""
    qs = Matter.objects.filter(
        items__urn=str(urn), items__state=MatterItem.State.ATTACHED
    ).distinct()
    return qs.filter(status__in=Matter.OPEN) if open_only else qs


def source_urns(matter: Matter) -> list[str]:
    """The sources a search within the matter covers: its items and their mails' attachments."""
    urns: list[str] = []
    for item in attached(matter):
        urns.append(item.urn)
        if item.kind == "mail":
            mail = mail_of(item.urn)
            if mail is not None:
                urns.extend(a["urn"] for a in _attachments(mail))
    return list(dict.fromkeys(urns))


def search(matter: Matter, query: str, *, limit: int = 20):
    """Search only within the matter (its items and their attachments)."""
    return service.search_sources(query, urns=source_urns(matter), limit=limit)


def _attr(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)[1:-1]


def _date(value: datetime | None, *, date_only: bool = False) -> str:
    pattern = "%d.%m.%Y" if date_only else "%d.%m.%Y %H:%M"
    return timezone.localtime(value).strftime(pattern) if value else ""


def prompt_section(matter_urn: str, *, skip: tuple[str, ...] = ()) -> str:
    """The ``<matter>`` section for a skill: title, status, Christian's notes, then each item
    and dated note, oldest first. An item comes in its own ``<item>`` block with its text from
    the index (a mail with its attachments), a note in a ``<note>`` block. Items in ``skip``
    (already in their own section) are listed without text. Texts are shortened per item and in
    total; what no longer fits is listed by title only."""
    matter = get(matter_urn)
    if matter is None:
        return "<matter>\n(Vorgang nicht gefunden.)\n</matter>"
    per_item = settings.JEEVES_MATTER_ITEM_MAX_CHARS
    budget = settings.JEEVES_MATTER_PROMPT_MAX_CHARS
    infos = [describe(i.urn, title=i.title) for i in attached(matter)]
    dated: list[ItemInfo | MatterNote] = [*infos, *matter.dated_notes.all()]
    dated.sort(key=lambda i: i.occurred_at or timezone.now())
    head = (
        f'<matter title="{_attr(matter.title)}" status="{matter.status}" '
        f'contexts="{_attr(", ".join(matter.contexts or []))}"'
        + (
            f' agira_project="#{matter.agira_project} {_attr(matter.agira_project_name)}"'
            if matter.agira_project
            else ""
        )
        + ">"
    )
    parts = [head]
    if matter.notes.strip():
        parts.append(f"<notes>\n{matter.notes.strip()}\n</notes>")
    for info in dated:
        if isinstance(info, MatterNote):
            when = _date(info.occurred_at, date_only=not info.has_time)
            text = info.text[: max(min(per_item, budget), 0)]
            budget -= len(text)
            text = text or "(Gekürzt: für den Text war kein Platz mehr.)"
            parts.append(f'<note kind="{info.get_kind_display()}" date="{when}">\n{text}\n</note>')
            continue
        attrs = (
            f'urn="{info.urn}" kind="{info.kind}" title="{_attr(info.title)}" '
            f'date="{_date(info.occurred_at, date_only=info.date_only)}"'
        )
        if info.sender:
            attrs += f' sender="{_attr(info.sender)}"'
        if info.urn in skip:
            parts.append(f"<item {attrs}>(Steht oben in einem eigenen Abschnitt.)</item>")
            continue
        if info.removed:
            parts.append(f"<item {attrs}>(Aus dem Kontext entfernt, kein Text.)</item>")
            continue
        texts = []
        if info.known and budget > 0:
            text = service.text_for(info.urn, max_chars=min(per_item, budget))
            budget -= len(text)
            texts.append(text or "(Kein Text im Kontext.)")
            for attachment in info.attachments:
                if budget <= 0:
                    break
                text = service.text_for(attachment["urn"], max_chars=min(per_item, budget))
                if text:
                    budget -= len(text)
                    texts.append(
                        f'<attachment name="{_attr(attachment["name"])}">\n{text}\n</attachment>'
                    )
        elif info.known:
            texts.append("(Gekürzt: für den Text war kein Platz mehr.)")
        else:
            texts.append("(Verweis auf eine andere Anwendung; Jeeves kennt nur den Titel.)")
        parts.append(f"<item {attrs}>\n" + "\n".join(texts) + "\n</item>")
    if not dated:
        parts.append("(Noch keine Elemente.)")
    parts.append("</matter>")
    return "\n".join(parts)
