"""Uploaded files. Binary data lives in object storage, never in PostgreSQL."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.core.urn import URN


def upload_path(instance: Upload, filename: str) -> str:
    # Content-addressed: the original name is kept in the database only.
    return f"uploads/{instance.sha256[:2]}/{instance.sha256}"


class Upload(models.Model):
    file = models.FileField(upload_to=upload_path)
    sha256 = models.CharField(max_length=64, unique=True)
    original_name = models.CharField(_("Dateiname"), max_length=255)
    content_type = models.CharField(_("Typ"), max_length=150)
    size = models.PositiveBigIntegerField(_("Größe"))
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Upload")
        verbose_name_plural = _("Uploads")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.original_name

    @property
    def urn(self) -> URN:
        return URN("jeeves", "upload", str(self.pk))

    @property
    def is_pdf(self) -> bool:
        """PDFs open in the browser (inline, new tab); every other type stays a download."""
        return is_pdf(self.original_name, self.content_type)


def is_pdf(name: str, content_type: str = "") -> bool:
    """By type or, for mail attachments sent as ``application/octet-stream``, by file name."""
    return content_type.lower() == "application/pdf" or str(name).lower().endswith(".pdf")
