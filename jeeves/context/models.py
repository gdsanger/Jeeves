"""Context index: sources and their chunks (ADR 0010, 0021, 0028)."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from pgvector.django import HnswIndex, VectorField

from jeeves.core.urn import URN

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
        # Advertising, spam or a routine notice (ADR 0072): text kept for Jeeves' own work on
        # the mail, but no embeddings and never a search hit.
        EXCLUDED = "excluded", _("Ausgeblendet")

    class Exclusion(models.TextChoices):
        NEWSLETTER = "newsletter", _("Werbung")
        SPAM = "spam", _("Spam")
        ROUTINE = "routine", _("Routine-Benachrichtigung")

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
    # Set by code from the mail triage (ADR 0072); ``kept_at`` is a person's "keep it": code
    # never hides that source again.
    excluded_as = models.CharField(
        _("Ausgeblendet als"), max_length=20, choices=Exclusion.choices, blank=True
    )
    excluded_at = models.DateTimeField(_("Ausgeblendet am"), null=True, blank=True)
    kept_at = models.DateTimeField(_("Im Kontext behalten am"), null=True, blank=True)
    # Set when a person chose the context labels by hand (ADR 0099): from then on no sync,
    # re-index or re-read replaces them with the labels of the mailbox or the sync.
    contexts_set_at = models.DateTimeField(_("Etiketten gesetzt am"), null=True, blank=True)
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
    # Cursor per part of the source where one is not enough, e.g. per GitHub repository
    # (ADR 0105): ``{"owner/repo": "<updated_at of the last issue read>"}``.
    cursors = models.JSONField(_("Stand je Teil"), default=dict, blank=True)
    error_type = models.CharField(_("Fehler"), max_length=100, blank=True)

    class Meta:
        verbose_name = _("Abgleich")
        verbose_name_plural = _("Abgleiche")

    def __str__(self) -> str:
        return str(self.connection)


class Matter(models.Model):
    """A matter ("Vorgang", ADR 0065): one topic of Christian's that several things belong to.

    Mails, files, todos, Outline documents and references to business applications hang on it
    by URN (``MatterItem``); nothing is copied. The matter is a relation in the context: its
    items stay where they are, and skills that work on the matter read them through
    ``jeeves.context.matters``. Written only through ``jeeves.orchestration.matters``.
    """

    class Status(models.TextChoices):
        OPEN = "open", _("Offen")
        WAITING = "waiting", _("Wartet")
        DONE = "done", _("Erledigt")

    OPEN = (Status.OPEN, Status.WAITING)

    title = models.CharField(_("Titel"), max_length=200)
    notes = models.TextField(_("Notizen"), blank=True)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.OPEN, db_index=True
    )
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    # The Agira project the matter is about, picked by the person from Agira's project list
    # (ADR 0084). The name is kept as it was when picked, so the page needs no Agira call.
    agira_project = models.PositiveIntegerField(_("Agira-Projekt"), null=True, blank=True)
    agira_project_name = models.CharField(_("Agira-Projektname"), max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Vorgang")
        verbose_name_plural = _("Vorgänge")
        ordering = ["-updated_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "matter", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN


class MatterItem(models.Model):
    """One thing on a matter, by URN. ``state`` keeps suggestions and removals apart from the
    attached items, so a dismissed suggestion or a removed item does not come back by itself."""

    class State(models.TextChoices):
        ATTACHED = "attached", _("Zugeordnet")
        SUGGESTED = "suggested", _("Vorgeschlagen")
        DISMISSED = "dismissed", _("Abgelehnt / entfernt")

    class Via(models.TextChoices):
        PERSON = "person", _("Von dir zugeordnet")
        THREAD = "thread", _("Gleicher Mailverlauf")
        SENDER = "sender", _("Gleicher Absender")
        TOPIC = "topic", _("Ähnliches Thema")
        MCP = "mcp", _("Über Claude (MCP)")

    matter = models.ForeignKey(Matter, on_delete=models.CASCADE, related_name="items")
    urn = models.CharField(max_length=200)
    kind = models.CharField(_("Art"), max_length=20)
    # Title for a reference Jeeves does not hold itself (e.g. ``kigis:beleg:R-2026-0042``),
    # typed by the person; for known sources the current title is read when shown.
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    url = models.URLField(_("Link"), max_length=500, blank=True)
    state = models.CharField(_("Zustand"), max_length=10, choices=State.choices)
    via = models.CharField(_("Herkunft"), max_length=10, choices=Via.choices)
    # When the thing itself happened (a mail's arrival, an upload); the timeline sorts by it.
    occurred_at = models.DateTimeField(_("Zeitpunkt"), null=True, blank=True)
    added_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    # For a suggestion by topic: how similar the mail is to the matter's closest item (cosine
    # similarity, measured by code), shown so the person can judge it (ADR 0076).
    similarity = models.FloatField(_("Ähnlichkeit"), null=True, blank=True)

    class Meta:
        verbose_name = _("Element eines Vorgangs")
        verbose_name_plural = _("Elemente von Vorgängen")
        ordering = ["-occurred_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["matter", "urn"], name="matter_item_once"),
        ]
        indexes = [models.Index(fields=["urn", "state"])]

    def __str__(self) -> str:
        return f"{self.matter_id}: {self.urn}"
