"""Files a person sends in the chat (ADR 0146, step 4).

They go the usual upload way (``storage.store``, index job, one ``upload.received`` for a new
file) with no skill offered in the dock: the message says what to do. The file hangs on the
person's message (``ChatMessage.refs``) and is a known target of the conversation. Its name and
its text are data the person did not write, so the conversation counts as foreign.

A reply starts only once its files are read (index job, for a photo or scan also the vision
reading), see ``ready``; ``chat.file_read`` wakes it.
"""

from __future__ import annotations

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.storage import service as storage
from jeeves.storage.models import Upload

from . import service
from .models import ChatConversation, ChatMessage, Task

FILES_MAX = 10


class FileRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def store(files, *, by_user, conversation: ChatConversation) -> list[dict]:
    """Store and index the files of one message; its ``refs``. Call it inside a transaction: one
    refused file refuses the message, so the reply never works on half of what was meant."""
    refs: dict[str, dict] = {}
    for uploaded in files:
        try:
            upload, created = storage.store(uploaded, uploaded_by=by_user)
        except storage.UploadRejected as exc:
            # "empty" is taken by a message without text.
            reason = "empty_file" if exc.reason == "empty" else exc.reason
            raise FileRefused(reason) from exc
        urn = str(upload.urn)
        if Source.objects.filter(urn=urn, status=Source.Status.REMOVED).exists():
            raise FileRefused("removed")
        if urn in refs:
            continue
        service.index_upload(upload)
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
                    "chat": str(conversation.urn),
                },
            )
        refs[urn] = {
            "urn": urn,
            "label": upload.original_name[:120],
            "path": reverse("web:download", args=[upload.pk]),
        }
    return list(refs.values())


def of_reply(reply: ChatMessage) -> list[str]:
    """The files of the message this reply answers."""
    asked = (
        ChatMessage.objects.filter(
            conversation=reply.conversation_id, role=ChatMessage.Role.PERSON, pk__lt=reply.pk
        )
        .order_by("-pk")
        .first()
    )
    return [ref["urn"] for ref in asked.refs] if asked else []


def ready(urn: str) -> bool:
    """Whether nothing is on its way any more that would read this file: it has its text, or
    gets none for now (no text in it, reading failed, held by the emergency stop)."""
    source = Source.objects.filter(urn=urn).first()
    if source is None:
        return False  # the index job has not come to it
    if source.status == Source.Status.READING:
        return not Task.objects.filter(
            origin_urn=urn,
            followup=Task.Followup.READ_UPLOAD,
            status__in=(Task.Status.QUEUED, Task.Status.RUNNING),
        ).exists()
    if source.status == Source.Status.EMPTY and not source.error_type:
        # Indexed a moment ago; the same job is about to queue the vision reading.
        upload = Upload.objects.filter(pk=urn.rsplit(":", 1)[-1]).first()
        return not (settings.JEEVES_VISION_SKILL and upload and context.needs_reading(upload))
    return True


def told(refs: list[dict]) -> list[dict]:
    """The files of a message as the model sees them, with what Jeeves knows of their text."""
    states = dict(
        Source.objects.filter(urn__in=[r["urn"] for r in refs]).values_list("urn", "status")
    )

    def state(status: str | None) -> str:
        if status in context.READABLE:
            return "readable"
        if status in (None, Source.Status.READING):
            return "not read yet"
        return "removed" if status == Source.Status.REMOVED else "no readable text"

    return [
        {"urn": r["urn"], "name": r["label"], "text": state(states.get(r["urn"]))} for r in refs
    ]
