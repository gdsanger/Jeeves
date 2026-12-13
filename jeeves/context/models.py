"""Context index: sources and their chunks (ADR 0010, 0021, 0028)."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _
from pgvector.django import HnswIndex, VectorField

EMBEDDING_DIMENSIONS = 1024  # BGE-M3


class Source(models.Model):
    """One indexed thing (an upload, an Outline document), addressed by its URN."""

    class Status(models.TextChoices):
        INDEXED = "indexed", _("Indiziert")
        KEYWORDS_ONLY = "keywords", _("Nur Stichworte (ohne Embeddings)")
        READING = "reading", _("Wird erkannt")
        EMPTY = "empty", _("Kein Text")
        FAILED = "failed", _("Fehlgeschlagen")
        REMOVED = "removed", _("Aus dem Kontext entfernt")

    urn = models.CharField(max_length=200, unique=True)
    kind = models.CharField(_("Art"), max_length=20, db_index=True)
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    content_hash = models.CharField(max_length=64, blank=True)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    error_type = models.CharField(max_length=100, blank=True)
    embedding_model = models.CharField(max_length=100, blank=True)
    indexed_at = models.DateTimeField(null=True, blank=True)
    # Set when a person removed the source from the index (ADR 0056); the row stays as a
    # tombstone so a later sync or upload does not index it again.
    removed_at = models.DateTimeField(_("Entfernt am"), null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Quelle")
        verbose_name_plural = _("Quellen")
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return self.title or self.urn


class Chunk(models.Model):
    """A piece of a source's text. Queried only through ``jeeves.context.service``."""

    source = models.ForeignKey(Source, on_delete=models.CASCADE, related_name="chunks")
    index = models.PositiveIntegerField()
    text = models.TextField()
    embedding = VectorField(dimensions=EMBEDDING_DIMENSIONS, null=True, blank=True)
    embedding_model = models.CharField(max_length=100, blank=True)

    class Meta:
        verbose_name = _("Abschnitt")
        verbose_name_plural = _("Abschnitte")
        ordering = ["source", "index"]
        constraints = [models.UniqueConstraint(fields=["source", "index"], name="chunk_once")]
        indexes = [
            HnswIndex(
                name="chunk_embedding_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            )
        ]

    def __str__(self) -> str:
        return f"{self.source_id}#{self.index}"


class SyncState(models.Model):
    """Where the incremental sync of one source connection stands (ADR 0029)."""

    connection = models.OneToOneField(
        "jeeves_connections.Connection", on_delete=models.CASCADE, related_name="sync_state"
    )
    cursor = models.DateTimeField(_("Stand bis"), null=True, blank=True)
    last_sync_at = models.DateTimeField(_("Letzter Abgleich"), null=True, blank=True)
    last_full_at = models.DateTimeField(_("Letzter Vollabgleich"), null=True, blank=True)
    documents = models.PositiveIntegerField(_("Dokumente"), default=0)
    error_type = models.CharField(_("Fehler"), max_length=100, blank=True)

    class Meta:
        verbose_name = _("Abgleich")
        verbose_name_plural = _("Abgleiche")

    def __str__(self) -> str:
        return str(self.connection)
