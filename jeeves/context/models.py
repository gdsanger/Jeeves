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

    class DateBy(models.TextChoices):
        PERSON = "person", _("Von dir gesetzt")
        ARCHIVE = "archive", _("Beim Archivieren gelesen")
        VISION = "vision", _("Per Bilderkennung gelesen")
        TEXT = "text", _("Im Text gefunden")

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
    # The date an uploaded document itself carries (ADR 0147), and who read it. Set by a person
    # it stays, also when cleared; code only replaces what an equal or weaker reader found.
    document_date = models.DateField(_("Dokumentdatum"), null=True, blank=True)
    document_date_by = models.CharField(
        _("Dokumentdatum aus"), max_length=10, choices=DateBy.choices, blank=True
    )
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
        CHAT = "chat", _("Über den Chat")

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


class MatterNote(models.Model):
    """A dated note on a matter (ADR 0147): a call, a conversation or something done that left
    no mail or document. Christian's own words, shown in the timeline at ``occurred_at``.

    Belongs to its matter alone, so it is no ``MatterItem`` and has no URN. Written only
    through ``jeeves.orchestration.matters``."""

    class Kind(models.TextChoices):
        NOTE = "note", _("Notiz")
        CALL = "call", _("Telefonat")
        MEETING = "meeting", _("Gespräch")
        ACTION = "action", _("Aktion")

    matter = models.ForeignKey(Matter, on_delete=models.CASCADE, related_name="dated_notes")
    kind = models.CharField(_("Art"), max_length=10, choices=Kind.choices, default=Kind.NOTE)
    text = models.TextField(_("Notiz"))
    occurred_at = models.DateTimeField(_("Zeitpunkt"))
    # Without a time only the day counts; the clock part of ``occurred_at`` then just orders
    # the notes of one day.
    has_time = models.BooleanField(_("Mit Uhrzeit"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Notiz eines Vorgangs")
        verbose_name_plural = _("Notizen von Vorgängen")
        ordering = ["-occurred_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.matter_id}: {self.get_kind_display()}"


class Entity(models.Model):
    """A person, organization or project Christian deals with (ADR 0125).

    An entity carries one or more context labels (``privat``, ``perculasoft``, ``gds`` …), like
    matters and sources: a project ordered through one company for an end customer of another
    belongs to both. Stable identifiers (``EntityIdentifier``) tell entities apart, a
    name never does: two people called "Anna Maier" stay two entities until a person merges them.

    A merge only points the merged entity at the one it was merged into (``merged_into``);
    identifiers and relations stay where they are, so undoing a merge restores both histories.
    Written only through ``jeeves.orchestration.entities``; read through
    ``jeeves.context.entities``.
    """

    class Kind(models.TextChoices):
        PERSON = "person", _("Person")
        ORGANIZATION = "organization", _("Organisation")
        PROJECT = "project", _("Projekt")

    class State(models.TextChoices):
        CANDIDATE = "candidate", _("Zu prüfen")
        CONFIRMED = "confirmed", _("Bestätigt")

    kind = models.CharField(_("Art"), max_length=12, choices=Kind.choices)
    name = models.CharField(_("Name"), max_length=200)
    contexts = models.JSONField(_("Kontexte"), default=list)
    notes = models.TextField(_("Notizen"), blank=True)
    state = models.CharField(
        _("Zustand"), max_length=10, choices=State.choices, default=State.CANDIDATE
    )
    merged_into = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="merged"
    )
    merged_at = models.DateTimeField(null=True, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Person, Organisation oder Projekt")
        verbose_name_plural = _("Personen, Organisationen und Projekte")
        ordering = ["name", "pk"]
        indexes = [models.Index(fields=["on_behalf_of", "kind"])]

    def __str__(self) -> str:
        return self.name

    @property
    def urn(self) -> URN:
        return URN("jeeves", "entity", str(self.pk))


class EntityIdentifier(models.Model):
    """A stable identifier of an entity: an id in a business application (``kigis:partner``,
    ``kigis:kontakt``, ``kigis:projekt``, ``agira:project``) or a mail address (``email``).

    A stable id is unique per person, scheme and value, whatever contexts the entity carries,
    so a repeated import finds the entity it created before instead of creating another one.
    A mail address may be shared (ADR 0125)."""

    entity = models.ForeignKey(Entity, on_delete=models.CASCADE, related_name="identifiers")
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    scheme = models.CharField(_("Art"), max_length=30)
    value = models.CharField(_("Wert"), max_length=320)
    source_urn = models.CharField(_("Herkunft"), max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Kennung")
        verbose_name_plural = _("Kennungen")
        ordering = ["scheme", "value"]
        constraints = [
            # A stable id names one entity. A mail address does not: several companies of one
            # owner, or a company and its owner, may share one (ADR 0125).
            models.UniqueConstraint(
                fields=["on_behalf_of", "scheme", "value"],
                condition=~models.Q(scheme="email"),
                name="entity_identifier_once",
            ),
            models.UniqueConstraint(
                fields=["entity", "scheme", "value"],
                condition=models.Q(scheme="email"),
                name="entity_email_once",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.scheme}:{self.value}"


class EntityRelation(models.Model):
    """A typed relation from an entity to another entity or to an item (by URN).

    ``works_at`` (person → organization), ``member_of`` (person → project), ``project_of``
    (project → organization), ``concerns`` (an item such as a promise or matter → the entity)
    and ``same_as`` (a merge suggestion between two entities of the same name). Imports create
    relations as candidates; a person confirms or dismisses them. Unique per entity, relation
    and target, so a repeated import never adds a second row, and a dismissed relation is not
    brought back by one.
    """

    class Relation(models.TextChoices):
        WORKS_AT = "works_at", _("arbeitet bei")
        MEMBER_OF = "member_of", _("arbeitet mit an")
        PROJECT_OF = "project_of", _("Projekt von")
        CONCERNS = "concerns", _("betrifft")
        SAME_AS = "same_as", _("vielleicht dieselbe wie")

    class State(models.TextChoices):
        CANDIDATE = "candidate", _("Zu prüfen")
        CONFIRMED = "confirmed", _("Bestätigt")
        DISMISSED = "dismissed", _("Verworfen")

    class Origin(models.TextChoices):
        PERSON = "person", _("Von dir")
        KIGIS = "kigis", _("Import aus KiGis")
        AGIRA = "agira", _("Import aus Agira")
        NAME = "name", _("Gleicher Name")

    entity = models.ForeignKey(Entity, on_delete=models.CASCADE, related_name="relations")
    relation = models.CharField(_("Beziehung"), max_length=12, choices=Relation.choices)
    target_urn = models.CharField(_("Ziel"), max_length=200, db_index=True)
    state = models.CharField(_("Zustand"), max_length=10, choices=State.choices)
    origin = models.CharField(_("Herkunft"), max_length=10, choices=Origin.choices)
    source_urn = models.CharField(_("Quelle"), max_length=200, blank=True)
    external_id = models.CharField(_("Externe Kennung"), max_length=200, blank=True)
    valid_from = models.DateField(_("Gültig ab"), null=True, blank=True)
    valid_to = models.DateField(_("Gültig bis"), null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Beziehung")
        verbose_name_plural = _("Beziehungen")
        ordering = ["relation", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["entity", "relation", "target_urn"], name="entity_relation_once"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.entity_id} {self.relation} {self.target_urn}"
