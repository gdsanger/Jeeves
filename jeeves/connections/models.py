"""Connections, tool catalogue and mailboxes (ADR 0017-0019)."""

from __future__ import annotations

import hashlib
import json

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.core import crypto
from jeeves.core.urn import URN


class Connection(models.Model):
    """One external service. The secret is encrypted and never shown again after saving."""

    class Kind(models.TextChoices):
        M365 = "m365", _("Microsoft 365")
        MCP = "mcp", _("MCP-Server")
        OUTLINE = "outline", _("Outline (nur lesend)")
        # A read-only GitHub token for the code research (ADR 0057); no tools, no writes.
        GITHUB = "github", _("GitHub (nur lesend)")
        # Its own token (Issues: read and write): creates GitHub issues, nothing else (ADR 0106).
        GITHUB_ISSUES = "gh_issues", _("GitHub-Issues anlegen")
        # Its own narrow token (Actions: write, one repository): dispatches the agent workflow of
        # an approved improvement, nothing else (ADR 0135).
        GITHUB_ACTIONS = "gh_actions", _("GitHub-Agent auslösen")
        # Web search (Brave Search API key as secret) and page fetching, read only (ADR 0087).
        WEB = "web", _("Websuche (Brave)")
        # Web analytics of the person's own website, read only (ADR 0143).
        UMAMI = "umami", _("Umami (nur lesend)")

    name = models.CharField(_("Name"), max_length=100)
    # Lower case only: watches, rules and skills name a connection by this exact identifier,
    # and "Sentry" next to "sentry" looked right in the admin while nothing found it.
    slug = models.SlugField(
        _("Kennung"),
        max_length=50,
        unique=True,
        validators=[
            RegexValidator(
                r"^[a-z0-9_-]+$",
                _("Nur Kleinbuchstaben, Ziffern, Bindestrich und Unterstrich."),
            )
        ],
    )
    kind = models.CharField(_("Art"), max_length=10, choices=Kind.choices)
    config = models.JSONField(
        _("Konfiguration"),
        default=dict,
        blank=True,
        help_text=_("Nur nicht geheime Werte, z. B. URL, Tenant-ID, Client-ID."),
    )
    secret_encrypted = models.TextField(blank=True, editable=False)
    daily_write_limit = models.PositiveIntegerField(_("Schreibaktionen pro Tag"), default=20)
    enabled = models.BooleanField(_("Aktiv"), default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Verbindung")
        verbose_name_plural = _("Verbindungen")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def urn(self) -> URN:
        return URN("jeeves", "connection", self.slug)

    def set_secret(self, value: str) -> None:
        self.secret_encrypted = crypto.encrypt(value) if value else ""

    def get_secret(self) -> str:
        return crypto.decrypt(self.secret_encrypted) if self.secret_encrypted else ""

    @property
    def has_secret(self) -> bool:
        return bool(self.secret_encrypted)


def schema_hash(name: str, description: str, input_schema: dict) -> str:
    """Fingerprint of everything a model reads about a tool. Any change re-blocks the tool."""
    canonical = json.dumps(
        {"name": name, "description": description, "input_schema": input_schema},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class Tool(models.Model):
    """A tool offered by a connection. Blocked until a person classifies it."""

    class Classification(models.TextChoices):
        UNCLASSIFIED = "unclassified", _("Nicht eingestuft")
        READ = "read", _("Lesend")
        WRITE = "write", _("Schreibend")
        BLOCKED = "blocked", _("Gesperrt")

    connection = models.ForeignKey(Connection, on_delete=models.CASCADE, related_name="tools")
    name = models.CharField(_("Name"), max_length=200)
    description = models.TextField(_("Beschreibung"), blank=True)
    input_schema = models.JSONField(_("Eingabeschema"), default=dict)
    schema_hash = models.CharField(max_length=64)
    annotations = models.JSONField(
        _("Hinweise des Servers"),
        default=dict,
        blank=True,
        help_text=_(
            "MCP-Annotationen wie readOnlyHint/destructiveHint. Nur ein Vorschlag für die "
            "Einstufung, nie die Einstufung selbst."
        ),
    )
    classification = models.CharField(
        _("Einstufung"),
        max_length=12,
        choices=Classification.choices,
        default=Classification.UNCLASSIFIED,
    )
    target_args = models.JSONField(
        _("Ziel-Argumente"),
        default=list,
        blank=True,
        help_text=_("Argumente, die ein Ziel bestimmen; sie kommen nie aus Modellausgaben."),
    )
    classified_at = models.DateTimeField(null=True, blank=True)
    classified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Werkzeug")
        verbose_name_plural = _("Werkzeuge")
        ordering = ["connection__name", "name"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "name"], name="tool_unique_per_conn")
        ]

    def __str__(self) -> str:
        return f"{self.connection.slug}/{self.name}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "tool", f"{self.connection.slug}/{self.name}")

    @property
    def is_callable(self) -> bool:
        return self.removed_at is None and self.classification in (
            self.Classification.READ,
            self.Classification.WRITE,
        )


class ToolInvocation(models.Model):
    """Ledger of tool calls. Metadata only; arguments and results are not stored."""

    class Status(models.TextChoices):
        OK = "ok", _("Erfolgreich")
        ERROR = "error", _("Fehler")
        REFUSED = "refused", _("Abgewiesen")

    connection = models.ForeignKey(Connection, on_delete=models.PROTECT, related_name="+")
    tool = models.ForeignKey(Tool, null=True, on_delete=models.SET_NULL, related_name="+")
    tool_name = models.CharField(max_length=200)
    is_write = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=Status.choices)
    error_type = models.CharField(max_length=100, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    duration_ms = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _("Werkzeugaufruf")
        verbose_name_plural = _("Werkzeugaufrufe")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.tool_name} {self.status}"


class Mailbox(models.Model):
    """A watched Microsoft 365 mail folder, read through Graph delta queries."""

    connection = models.ForeignKey(
        Connection,
        on_delete=models.CASCADE,
        related_name="mailboxes",
        limit_choices_to={"kind": Connection.Kind.M365},
    )
    address = models.EmailField(_("Postfach"))
    folder = models.CharField(_("Ordner"), max_length=100, default="inbox")
    delta_link = models.TextField(blank=True, editable=False)
    baseline_at = models.DateTimeField(_("Beobachtet ab"), null=True, blank=True, editable=False)
    last_sync_at = models.DateTimeField(_("Letzter Abgleich"), null=True, blank=True)
    # Why the last sync failed, as codes only (no content); cleared by the next success.
    sync_error = models.CharField(
        _("Fehler beim Abgleich"), max_length=200, blank=True, editable=False
    )
    sync_error_at = models.DateTimeField(null=True, blank=True, editable=False)
    enabled = models.BooleanField(_("Aktiv"), default=True)
    signature = models.TextField(
        _("Signatur"),
        blank=True,
        help_text=_(
            "Wird an jede Mail aus diesem Postfach angehängt. Klartext oder HTML (z. B. aus "
            "Outlook); HTML wird auf Text, Tabellen und Inline-Stile bereinigt, Bilder werden "
            "entfernt."
        ),
    )
    contexts = models.JSONField(
        _("Standard-Kontexte"),
        default=list,
        blank=True,
        help_text=_("Kontexte, die neue Mails dieses Postfachs als Hinweis tragen (F30)."),
    )
    # Sent Items of this address, read for follow-ups (ADR 0079). Only one mailbox row per
    # connection and address reads them (the first, as for senders); its own delta link.
    watch_sent = models.BooleanField(
        _("Gesendete Mails nachfassen"),
        default=True,
        help_text=_(
            "Gesendete Mails, die eine Antwort erwarten, merken und nach einigen Tagen ohne "
            "Antwort eine Erinnerung vorschlagen."
        ),
    )
    sent_delta_link = models.TextField(blank=True, editable=False)
    sent_baseline_at = models.DateTimeField(
        _("Gesendete beobachtet ab"), null=True, blank=True, editable=False
    )
    sent_sync_error = models.CharField(
        _("Fehler beim Abgleich der Gesendeten"), max_length=200, blank=True, editable=False
    )

    class Meta:
        verbose_name = _("Postfach")
        verbose_name_plural = _("Postfächer")
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "address", "folder"], name="mailbox_unique_folder"
            )
        ]

    def __str__(self) -> str:
        return f"{self.address} ({self.folder})"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "mailbox", str(self.pk))


class MailMessage(models.Model):
    """One mail that arrived in a watched mailbox after its baseline (ADR 0034).

    Metadata only. The text lives in the context index under this mail's URN, attachments in
    storage (their URNs are listed here). Microsoft 365 stays the system of record.
    """

    class Status(models.TextChoices):
        NEW = "new", _("Neu")
        INGESTED = "ingested", _("Übernommen")
        FAILED = "failed", _("Fehlgeschlagen")

    mailbox = models.ForeignKey(Mailbox, on_delete=models.PROTECT, related_name="messages")
    graph_id = models.CharField(max_length=300)
    internet_message_id = models.CharField(max_length=500, blank=True)
    conversation_id = models.CharField(max_length=300, blank=True)
    subject = models.CharField(_("Betreff"), max_length=500, blank=True)
    sender = models.CharField(_("Absender"), max_length=320, blank=True)
    received_at = models.DateTimeField(_("Empfangen"), null=True, blank=True)
    has_attachments = models.BooleanField(default=False)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.NEW
    )
    error_type = models.CharField(max_length=100, blank=True)
    attachments = models.JSONField(_("Anhänge"), default=list, blank=True)
    event_urn = models.CharField(max_length=200, blank=True)
    # When the mail was compared with the open matters by topic (ADR 0076); set once, also when
    # nothing matched, so a mail is checked only once.
    topic_checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Mail")
        verbose_name_plural = _("Mails")
        ordering = ["-received_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["mailbox", "graph_id"], name="mail_once_per_mailbox")
        ]

    def __str__(self) -> str:
        return self.subject or self.graph_id

    @property
    def urn(self) -> URN:
        return URN("jeeves", "mail", str(self.pk))


class OAuthGrant(models.Model):
    """OAuth state of one MCP connection (ADR 0032). Tokens and client secret are encrypted
    together in one blob and never shown; only status and expiry are visible."""

    class Status(models.TextChoices):
        PENDING = "pending", _("Anmeldung läuft")
        ACTIVE = "active", _("Verbunden")
        NEEDS_LOGIN = "needs_login", _("Anmeldung nötig")

    connection = models.OneToOneField(Connection, on_delete=models.CASCADE, related_name="oauth")
    status = models.CharField(
        _("Status"), max_length=12, choices=Status.choices, default=Status.PENDING
    )
    issuer = models.URLField(_("Aussteller"), blank=True)
    client_id = models.CharField(max_length=300, blank=True)
    scope = models.CharField(_("Berechtigungen"), max_length=500, blank=True)
    secrets_encrypted = models.TextField(blank=True, editable=False)
    expires_at = models.DateTimeField(_("Token gültig bis"), null=True, blank=True)
    error_type = models.CharField(_("Fehler"), max_length=100, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("OAuth-Anmeldung")
        verbose_name_plural = _("OAuth-Anmeldungen")

    def __str__(self) -> str:
        return f"{self.connection} ({self.status})"

    def get_secrets(self) -> dict:
        if not self.secrets_encrypted:
            return {}
        return json.loads(crypto.decrypt(self.secrets_encrypted))

    def set_secrets(self, values: dict) -> None:
        self.secrets_encrypted = crypto.encrypt(json.dumps(values)) if values else ""


class SentMail(models.Model):
    """A mail sent from a watched address, read from its Sent Items (ADR 0079).

    Header data plus the mail's own new text (Graph ``uniqueBody``, without the quoted thread),
    cut short: what the follow-up skill needs to write a reminder. Whether it waits for an
    answer is decided by code (``jeeves.orchestration.follow_ups``) or by the person, never by a
    model. ``recipient`` is the one To address the reminder may go to; a mail to several To
    recipients is not followed up.
    """

    class Status(models.TextChoices):
        NEW = "new", _("Neu")
        WATCHING = "watching", _("Wartet auf Antwort")
        ANSWERED = "answered", _("Beantwortet")
        SUPERSEDED = "superseded", _("Später nachgeschrieben")
        DISMISSED = "dismissed", _("Erledigt")
        IGNORED = "ignored", _("Keine Antwort erwartet")
        FAILED = "failed", _("Nicht lesbar")

    OPEN = (Status.WATCHING,)

    mailbox = models.ForeignKey(Mailbox, on_delete=models.PROTECT, related_name="sent")
    graph_id = models.CharField(max_length=300)
    internet_message_id = models.CharField(max_length=500, blank=True)
    conversation_id = models.CharField(max_length=300, blank=True, db_index=True)
    subject = models.CharField(_("Betreff"), max_length=500, blank=True)
    recipient = models.CharField(_("Empfänger"), max_length=320, blank=True)
    recipient_name = models.CharField(_("Name"), max_length=200, blank=True)
    to_count = models.PositiveSmallIntegerField(default=0)
    sent_at = models.DateTimeField(_("Gesendet"), null=True, blank=True)
    excerpt = models.TextField(_("Text"), blank=True)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.NEW
    )
    # Why code watches or ignores it (a short code, e.g. "question", "several_recipients").
    reason = models.CharField(max_length=40, blank=True)
    follow_up_on = models.DateField(_("Nachfassen am"), null=True, blank=True)
    # The person changed status or date: code no longer overrides it (answers still close it).
    by_person = models.BooleanField(default=False)
    answered_by = models.CharField(max_length=200, blank=True)  # URN of the answer
    draft_task_urn = models.CharField(max_length=200, blank=True)
    reminders = models.PositiveSmallIntegerField(_("Erinnerungen"), default=0)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Gesendete Mail")
        verbose_name_plural = _("Gesendete Mails")
        ordering = ["-sent_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["mailbox", "graph_id"], name="sent_once_per_mailbox")
        ]

    def __str__(self) -> str:
        return self.subject or self.graph_id

    @property
    def urn(self) -> URN:
        return URN("jeeves", "sent_mail", str(self.pk))
