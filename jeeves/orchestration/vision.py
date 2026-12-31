"""Reading images and scans with vision (ADR 0047).

- An upload that is an image, or a PDF without a text layer, has no text after indexing.
  ``read_upload`` then queues the reading skill (``JEEVES_VISION_SKILL``, category A, AI-first)
  as an autonomous task: it is held while the emergency stop is on, like every autonomous task.
- The skill sees the file through the AI gateway (``jeeves.context.attachment_for``) and returns
  a short description, the text it can read and a rough document type. It writes nothing:
  ``apply_reading`` (code) indexes that as the upload's text, so search, MCP ``read_source`` and
  the ``<file>`` section of every later skill run find it.
- Afterwards the suggestions offered for the upload are ranked, now with the text, and the file
  is compared with the open matters (ADR 0094). A failed reading ranks them too: the ranking
  then gets the file itself attached.
- A failed or unclear reading leaves the upload without text (status "Kein Text", with the
  reason). It is never retried automatically; a new upload of the same file does not repeat
  it either once it succeeded.
"""

from __future__ import annotations

from django.conf import settings
from django.db import transaction

from jeeves.audit import service as audit
from jeeves.context import service as context
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload

from . import matters, service
from .models import Task

TEXT_MAX = 50_000
DESCRIPTION_MAX = 1_000


def read_upload(upload) -> Task | None:
    """Queue the reading skill for an upload that needs it. ``None`` if nothing to do."""
    skill = settings.JEEVES_VISION_SKILL
    if not skill or not context.needs_reading(upload):
        return None
    if context.attachment_for(str(upload.urn)) is None:
        # HEIC, a PDF above the page limit, a broken file: no model call for nothing.
        context.reading_failed(str(upload.urn), "vision_unsupported")
        return None
    with transaction.atomic():
        task = service.submit(
            Task.Kind.SKILL,
            skill,
            {
                "upload_urn": str(upload.urn),
                "filename": upload.original_name,
                "content_type": upload.content_type,
            },
            on_behalf_of=upload.uploaded_by,
            origin=Task.Origin.EVENT,
            origin_urn=str(upload.urn),
            followup=Task.Followup.READ_UPLOAD,
        )
        context.mark_reading(str(upload.urn))
    return task


def _text(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def apply_reading(task: Task, run) -> bool:
    """Index a reading result as the upload's text (code writes, the skill only answered)."""
    urn = task.origin_urn
    result = run.result if run is not None else None
    if run is None or run.status != SkillRun.Status.OK or not isinstance(result, dict):
        reason = "vision_timeout" if run is None else f"vision_{run.status}"
        context.reading_failed(urn, reason)
        service.rerank_offers(urn, by_user=task.on_behalf_of)
        return False
    description = _text(result.get("description"), DESCRIPTION_MAX)
    text = _text(result.get("text"), TEXT_MAX)
    if not description and not text:
        context.reading_failed(urn, "vision_empty")
        service.rerank_offers(urn, by_user=task.on_behalf_of)
        return False
    source = context.index_reading(
        urn,
        description=description,
        text=text,
        document_type=_text(result.get("document_type"), 40),
        document_date=_text(result.get("document_date"), 10),
        run_urn=str(run.urn),
    )
    if source is None:
        return False
    audit.record(
        action="context.upload_read",
        on_behalf_of=task.on_behalf_of,
        object_urn=urn,
        skill=f"skill:{run.skill}",
        details={"run": str(run.urn), "characters": len(text)},
    )
    service.rerank_offers(urn, by_user=task.on_behalf_of)
    upload_id = urn.removeprefix(service.UPLOAD_URN_PREFIX)
    upload = Upload.objects.filter(pk=upload_id).first() if upload_id.isdigit() else None
    if upload is not None and service.has_offers(urn):
        matters.suggest_upload(upload)
    return True
