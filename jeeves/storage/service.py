"""The only way files enter Jeeves (CLAUDE.md).

Files are stored content-addressed in the default storage (S3 of KiGis or the local
filesystem). The same content uploaded twice is stored once. Files are delivered only through
authenticated views, never via storage URLs.
"""

from __future__ import annotations

import hashlib
import mimetypes

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction

from jeeves.audit import service as audit

from .models import Upload


class UploadRejected(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def store(uploaded_file, *, uploaded_by) -> tuple[Upload, bool]:
    """Store a Django ``UploadedFile``. Returns ``(upload, created)``."""
    if uploaded_file.size > settings.JEEVES_UPLOAD_MAX_BYTES:
        raise UploadRejected("File is too large.", reason="too_large")
    if uploaded_file.size == 0:
        raise UploadRejected("File is empty.", reason="empty")
    digest = hashlib.sha256()
    for chunk in uploaded_file.chunks():
        digest.update(chunk)
    sha256 = digest.hexdigest()
    existing = Upload.objects.filter(sha256=sha256).first()
    if existing:
        return existing, False
    uploaded_file.seek(0)
    name = (uploaded_file.name or "datei").rsplit("/", 1)[-1][:255]
    content_type = (
        mimetypes.guess_type(name)[0]
        or getattr(uploaded_file, "content_type", "")
        or "application/octet-stream"
    )
    upload = Upload(
        sha256=sha256,
        original_name=name,
        content_type=content_type,
        size=uploaded_file.size,
        uploaded_by=uploaded_by,
    )
    try:
        with transaction.atomic():
            upload.file.save(sha256, ContentFile(uploaded_file.read()), save=False)
            upload.save()
    except IntegrityError:
        return Upload.objects.get(sha256=sha256), False
    audit.record(
        action="storage.uploaded",
        actor_user=uploaded_by,
        on_behalf_of=uploaded_by,
        object_urn=upload.urn,
        details={"size": upload.size, "content_type": content_type},
    )
    return upload, True
