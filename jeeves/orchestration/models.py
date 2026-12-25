"""Events, tasks and the autonomy switch (ADR 0026)."""

from __future__ import annotations

import datetime

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from jeeves.core.urn import URN


class Event(models.Model):
    """Something happened. ``(source, external_id)`` makes accepting it idempotent."""

    source = models.CharField(_("Quelle"), max_length=64)
    external_id = models.CharField(max_length=200)
    type = models.CharField(_("Typ"), max_length=100, db_index=True)
    occurred_at = models.DateTimeField(_("Zeitpunkt"))
    object_urn = models.CharField(_("Objekt"), max_length=200, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Ereignis")
        verbose_name_plural = _("Ereignisse")
        ordering = ["-received_at"]
        constraints = [models.UniqueConstraint(fields=["source", "external_id"], name="event_once")]

    def __str__(self) -> str:
        return f"{self.source}/{self.type} {self.external_id}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "event", str(self.pk))


class Task(models.Model):
    """Something Jeeves is to do. Every skill or agent run has a task as its origin."""

    class Kind(models.TextChoices):
        SKILL = "skill", _("Skill")
        AGENT = "agent", _("Agent")
        # Read-only code research with the Claude Agent SDK (ADR 0057); never writes.
        RESEARCH = "research", _("Code-Recherche")
        CAPABILITY = "capability", _("Fähigkeitsprüfung")
        # One reply in the chat (ADR 0146); read only.
        CHAT = "chat", _("Chat")

    class Origin(models.TextChoices):
        USER = "user", _("Christian")
        EVENT = "event", _("Ereignis")
        SCHEDULE = "schedule", _("Zeitplan")

    class Status(models.TextChoices):
        QUEUED = "queued", _("Wartet")
        RUNNING = "running", _("Läuft")
        HELD = "held", _("Angehalten")
        DONE = "done", _("Erledigt")
        FAILED = "failed", _("Fehlgeschlagen")
        CANCELLED = "cancelled", _("Abgebrochen")

    class Followup(models.TextChoices):
        NONE = "", _("–")
        RANK_SUGGESTIONS = "rank_suggestions", _("Vorschläge sortieren")
        QUALIFY_TODO = "qualify_todo", _("Aufgabe qualifizieren")
        READ_UPLOAD = "read_upload", _("Bild erkennen")
        SUPPORT_CASE = "support_case", _("Support-Fall ausarbeiten")
        ARCHIVE_UPLOAD = "archive_upload", _("Archivieren")
        AUTHOR_SKILL = "author_skill", _("Skill entwerfen")
        WEB_RESEARCH = "web_research", _("Web-Recherche")
        MATTER_MAIL = "matter_mail", _("Mail am Vorgang vorschlagen")
        EXTRACT_COMMITMENTS = "commitments", _("Zusagen finden")
        SOCIAL_POST = "social_post", _("Social-Post vorschlagen")

    OPEN = (Status.QUEUED, Status.RUNNING, Status.HELD)

    kind = models.CharField(_("Art"), max_length=10, choices=Kind.choices)
    name = models.CharField(_("Skill/Agent"), max_length=64)
    inputs = models.JSONField(_("Eingaben"), default=dict)
    origin = models.CharField(_("Ursprung"), max_length=10, choices=Origin.choices)
    origin_urn = models.CharField(_("Auslöser"), max_length=200, blank=True)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    result = models.JSONField(_("Ergebnisdaten"), default=dict, blank=True)
    result_status = models.CharField(_("Ergebnis"), max_length=10, blank=True)
    error_type = models.CharField(max_length=100, blank=True)
    run_urn = models.CharField(_("Lauf"), max_length=200, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    followup = models.CharField(max_length=20, choices=Followup.choices, blank=True, default="")
    # The person picked this skill for this file: it is carried out, not questioned (ADR 0144).
    chosen = models.BooleanField(_("Von Christian vorgegeben"), default=False)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Auftrag")
        verbose_name_plural = _("Aufträge")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "updated_at"])]

    def __str__(self) -> str:
        return f"{self.kind}:{self.name} #{self.pk} {self.status}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "task", str(self.pk))

    @property
    def autonomous(self) -> bool:
        return self.origin != self.Origin.USER


class Autonomy(models.Model):
    """Emergency stop. While paused, tasks not started by the user are held and category A
    proposals stay pending instead of being approved by rule."""

    paused = models.BooleanField(_("Angehalten"), default=False)
    changed_at = models.DateTimeField(null=True, blank=True)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        verbose_name = _("Autonomie")
        verbose_name_plural = _("Autonomie")

    def __str__(self) -> str:
        return "paused" if self.paused else "running"

    @classmethod
    def current(cls) -> Autonomy:
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Suggestion(models.Model):
    """An action Jeeves offers for an upload, a mail or a todo (ADR 0027, ADR 0067).

    Candidates come from skills that declare ``suggest_for``; a ranking skill only orders them
    and says how well each fits.
    A click turns a suggestion into a user task; nothing runs before that.
    """

    class Status(models.TextChoices):
        OFFERED = "offered", _("Angeboten")
        ACCEPTED = "accepted", _("Angenommen")
        DISMISSED = "dismissed", _("Verworfen")

    class Fit(models.TextChoices):
        """How well the ranking skill judged the suggestion to fit (ADR 0067); empty = unranked."""

        GOOD = "good", _("Passt gut")
        POSSIBLE = "possible", _("Möglich")
        UNLIKELY = "unlikely", _("Eher nicht")

    source_urn = models.CharField(_("Anlass"), max_length=200, db_index=True)
    kind = models.CharField(
        _("Art"),
        max_length=10,
        choices=[
            (kind, kind.label)
            for kind in Task.Kind
            if kind not in (Task.Kind.CAPABILITY, Task.Kind.CHAT)
        ],
    )
    name = models.CharField(_("Skill/Agent"), max_length=64)
    label = models.CharField(_("Vorschlag"), max_length=80)
    reason = models.CharField(_("Begründung"), max_length=200, blank=True)
    fit = models.CharField(_("Passung"), max_length=10, choices=Fit.choices, blank=True)
    inputs = models.JSONField(_("Eingaben"), default=dict)
    rank = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.OFFERED
    )
    task_urn = models.CharField(_("Auftrag"), max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Vorschlag (Angebot)")
        verbose_name_plural = _("Vorschläge (Angebote)")
        ordering = ["rank", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["source_urn", "name"], name="suggestion_once_per_source"
            )
        ]

    def __str__(self) -> str:
        return self.label

    @property
    def urn(self) -> URN:
        return URN("jeeves", "suggestion", str(self.pk))


class Notice(models.Model):
    """Something in a business application waits for the person (ADR 0036).

    Filled only by code from a read tool (``jeeves.orchestration.notices``), never by a model.
    A notice only points somewhere: Jeeves takes no action on it. It is resolved as soon as the
    source no longer lists it.
    """

    source = models.CharField(_("Quelle"), max_length=64)
    key = models.CharField(max_length=200)
    title = models.CharField(_("Titel"), max_length=300)
    reason = models.CharField(_("Grund"), max_length=120, blank=True)
    detail = models.CharField(_("Details"), max_length=300, blank=True)
    url = models.URLField(_("Link"), max_length=500, blank=True)
    links = models.JSONField(_("Weitere Links"), default=list, blank=True)
    # Code-built values of the source object (e.g. a Sentry issue's short id and project, a KiGis
    # invoice's open amount and due date), read by follow-ups such as
    # ``jeeves.orchestration.sentry`` and the KiGis tile. Never model output.
    data = models.JSONField(_("Daten"), default=dict, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # The person said "nothing to do" (ADR 0041). Stays while the source keeps listing the case;
    # cleared when the case comes back after it had been resolved (e.g. a Sentry regression).
    dismissed_at = models.DateTimeField(_("Verworfen am"), null=True, blank=True)

    class Meta:
        verbose_name = _("Hinweis")
        verbose_name_plural = _("Hinweise")
        ordering = ["-first_seen_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["source", "key"], name="notice_once")]

    def __str__(self) -> str:
        return f"{self.source}: {self.title}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "notice", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None and self.dismissed_at is None

    @property
    def source_label(self) -> str:
        from .notices import source_label

        return source_label(self.source)

    @property
    def analysis(self):
        """For a Sentry notice: the task that analyses its error (ADR 0040), else ``None``."""
        from .sentry import analysis_of

        return analysis_of(self)


class Todo(models.Model):
    """A task of Christian's, held in Jeeves (ADR 0042).

    Captured in seconds (``text`` is the person's raw words and never changes), qualified by a
    skill with the context Jeeves has (title, description, priority, due date, recommendation),
    then done in Jeeves or handed over to a business application (an Agira issue) through a
    suggestion the person accepts. Not to be confused with ``Task`` ("Auftrag"): that is work
    Jeeves itself does.
    """

    class Status(models.TextChoices):
        OPEN = "open", _("Offen")
        HANDED_OVER = "handed_over", _("Übergeben")
        DONE = "done", _("Erledigt")

    class Next(models.TextChoices):
        NONE = "", _("–")
        SELF = "self", _("Selbst erledigen")
        AGIRA = "agira", _("Als Issue nach Agira")
        KIGIS_TIME = "kigis_time", _("Zeit in KiGis erfassen")

    class Qualification(models.TextChoices):
        NONE = "", _("Noch nicht")
        RUNNING = "running", _("Läuft")
        DONE = "done", _("Qualifiziert")
        FAILED = "failed", _("Fehlgeschlagen")

    PRIORITIES = [(1, _("Hoch")), (2, _("Wichtig")), (3, _("Normal")), (4, _("Bei Gelegenheit"))]

    text = models.TextField(_("Erfasst"), max_length=4000)
    # The text is what the person typed. ``False`` also means unknown: the text may come from a
    # mail or another source, so the chat treats it as foreign (ADR 0146).
    own_words = models.BooleanField(_("Selbst geschrieben"), default=False)
    title = models.CharField(_("Titel"), max_length=200)
    description = models.TextField(_("Beschreibung"), blank=True)
    priority = models.PositiveSmallIntegerField(_("Priorität"), choices=PRIORITIES, default=3)
    due_on = models.DateField(_("Fällig am"), null=True, blank=True)
    # When Christian wants to look at the todo again, e.g. to follow up on something he waits
    # for (ADR 0055). Set only by the person, never by a qualification.
    follow_up_on = models.DateField(_("Wiedervorlage am"), null=True, blank=True)
    product = models.CharField(_("Produkt"), max_length=100, blank=True)
    # Planning (ADR 0121), set only by the person, never by a qualification. No estimate means
    # the day plan lists the todo as "Dauer fehlt" instead of guessing one.
    estimate_minutes = models.PositiveSmallIntegerField(_("Dauer (Minuten)"), null=True, blank=True)
    not_before = models.DateTimeField(_("Frühestens ab"), null=True, blank=True)
    blocked_by = models.CharField(
        _("Blockiert durch"),
        max_length=200,
        blank=True,
        help_text=_("Leer lassen, wenn nichts im Weg steht."),
    )
    splittable = models.BooleanField(
        _("Darf aufgeteilt werden"),
        default=False,
        help_text=_("Nur dann plant der Tagesplan die Aufgabe in mehrere freie Lücken."),
    )
    next_step = models.CharField(
        _("Empfehlung"), max_length=12, choices=Next.choices, blank=True, default=""
    )
    next_reason = models.CharField(_("Begründung"), max_length=300, blank=True)
    qualification = models.CharField(
        _("Qualifizierung"), max_length=10, choices=Qualification.choices, blank=True, default=""
    )
    # Why the last qualification failed: the run's error type (e.g. ``http_400``,
    # ``budget_exceeded``), ``unclear`` or ``timeout``. Metadata only, never model text.
    qualification_error = models.CharField(max_length=100, blank=True)
    qualified_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        _("Status"), max_length=12, choices=Status.choices, default=Status.OPEN, db_index=True
    )
    task_urn = models.CharField(_("Übergabe-Auftrag"), max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Aufgabe")
        verbose_name_plural = _("Aufgaben")
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "todo", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.status == self.Status.OPEN

    QUALIFICATION_PROBLEMS = {
        "unclear": _("Ich konnte mit der Notiz nichts Eindeutiges anfangen."),
        "timeout": _("Die Qualifizierung hat zu lange gedauert und wurde abgebrochen."),
        "budget_exceeded": _("Das monatliche KI-Budget ist aufgebraucht."),
        "no_price": _("Für das Modell des Skills fehlt ein Preis in der Preistabelle."),
        "not_configured": _("Der KI-Zugang ist nicht eingerichtet (API-Schlüssel fehlt)."),
        "connection": _("Die KI war nicht erreichbar."),
        "refusal": _("Das Modell hat die Anfrage abgelehnt."),
        "skill_invalid": _("Der Qualifizierungs-Skill ist ungültig (Studio prüfen)."),
        "input_invalid": _("Die Eingaben passten nicht zum Skill."),
    }

    @property
    def qualification_problem(self) -> str:
        """German reason for a failed qualification, for the person."""
        error = self.qualification_error
        if not error:
            return ""
        if error in self.QUALIFICATION_PROBLEMS:
            return str(self.QUALIFICATION_PROBLEMS[error])
        if error.startswith("http_5"):
            return str(
                _("Die KI hatte eine Störung (%(code)s). Später neu anstoßen.") % {"code": error}
            )
        if error.startswith("http_"):
            return str(_("Die KI hat die Anfrage abgelehnt (%(code)s).") % {"code": error})
        return str(_("Technischer Fehler: %(code)s") % {"code": error})

    @property
    def overdue(self) -> bool:
        return bool(self.due_on and self.is_open and self.due_on < timezone.localdate())

    @property
    def follow_up_due(self) -> bool:
        """The follow-up date has come (today or earlier) and the todo is still open."""
        return bool(
            self.follow_up_on and self.is_open and self.follow_up_on <= timezone.localdate()
        )


class BackupRun(models.Model):
    """One database backup (ADR 0044). Written only by ``jeeves.orchestration.backup``.

    ``status`` is the only state: ``running`` until the job ends, then ``succeeded`` or
    ``failed`` (a timeout or an interrupted run is ``failed`` too). The systems panel reads the
    last success from here.
    """

    class Status(models.TextChoices):
        RUNNING = "running", _("Läuft")
        SUCCEEDED = "succeeded", _("Erfolgreich")
        FAILED = "failed", _("Fehlgeschlagen")

    status = models.CharField(
        _("Status"), max_length=16, choices=Status.choices, default=Status.RUNNING
    )
    started_at = models.DateTimeField(_("Begonnen"), default=timezone.now, db_index=True)
    finished_at = models.DateTimeField(_("Beendet"), null=True, blank=True)
    # Object keys of the stored file (daily, and weekly when this run also became one).
    keys = models.JSONField(_("Ablage"), default=list, blank=True)
    size = models.PositiveBigIntegerField(_("Größe"), null=True, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    encrypted = models.BooleanField(_("Verschlüsselt"), default=False)
    pruned = models.JSONField(_("Aufgeräumt"), default=list, blank=True)
    # Short, code-written reason ("dump", "encrypt", "upload", "timeout" …) plus a technical tail.
    error_step = models.CharField(_("Fehlerschritt"), max_length=32, blank=True)
    error = models.CharField(_("Fehler"), max_length=500, blank=True)

    class Meta:
        verbose_name = _("Datensicherung")
        verbose_name_plural = _("Datensicherungen")
        ordering = ["-started_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.started_at:%Y-%m-%d %H:%M} {self.status}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "backup", str(self.pk))


class CalendarEvent(models.Model):
    """An appointment as last read from a calendar source (ADR 0049).

    A snapshot for the dashboard, written only by ``jeeves.orchestration.calendar`` from a read
    tool, never by a model. ``source`` names where it comes from (``m365:<connection slug>``;
    later e.g. ``ics:<name>`` for free/busy only, where ``title`` stays empty). Bodies and
    attendees are never stored. Jeeves never writes to a calendar.
    """

    source = models.CharField(_("Quelle"), max_length=64)
    calendar = models.CharField(_("Kalender"), max_length=254)
    external_id = models.CharField(max_length=512)
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    starts_at = models.DateTimeField(_("Beginn"), db_index=True)
    ends_at = models.DateTimeField(_("Ende"))
    all_day = models.BooleanField(_("Ganztägig"), default=False)
    location = models.CharField(_("Ort"), max_length=200, blank=True)
    # Graph's ``showAs``: free, tentative, busy, oof, workingElsewhere, unknown.
    show_as = models.CharField(_("Anzeigen als"), max_length=20, blank=True)
    private = models.BooleanField(_("Privat"), default=False)
    url = models.URLField(_("Link"), max_length=1000, blank=True)
    join_url = models.URLField(_("Online-Besprechung"), max_length=1000, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    last_seen_at = models.DateTimeField()

    class Meta:
        verbose_name = _("Termin")
        verbose_name_plural = _("Termine")
        ordering = ["starts_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["source", "calendar", "external_id"], name="calendar_event_once"
            )
        ]

    def __str__(self) -> str:
        return f"{self.starts_at:%Y-%m-%d %H:%M} {self.title or self.show_as}"


class SourceSync(models.Model):
    """How the last reads of one source went: a notice watch or one calendar (ADR 0113).

    Written only by ``jeeves.orchestration.freshness.record`` after each attempt of a polling
    job, never by a model and never by a page view. ``last_success_at`` moves only on a complete
    read (an empty answer counts); a failed or partial attempt leaves it and the snapshot alone.
    ``error_code`` is a short code of ``a-z 0-9 _``, never a message of the remote system.
    """

    class Kind(models.TextChoices):
        WATCH = "watch", _("Beobachtung")
        CALENDAR = "calendar", _("Kalender")

    kind = models.CharField(max_length=16, choices=Kind.choices)
    key = models.CharField(max_length=320)
    label = models.CharField(_("Name"), max_length=200, blank=True)
    last_attempt_at = models.DateTimeField()
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_result_count = models.PositiveIntegerField(null=True, blank=True)
    complete = models.BooleanField(default=True)
    error_code = models.CharField(max_length=40, blank=True)
    # Attempts in a row without a complete read.
    failures = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _("Lesestand")
        verbose_name_plural = _("Lesestände")
        constraints = [models.UniqueConstraint(fields=["kind", "key"], name="source_sync_once")]

    def __str__(self) -> str:
        return f"{self.kind}:{self.key}"


# Agira's item statuses as the support case shows them (ADR 0097).
AGIRA_STATUS_LABELS = {
    "Inbox": _("Inbox"),
    "Backlog": _("Backlog"),
    "Working": _("In Arbeit"),
    "Review": _("Klärung"),
    "Integrated": _("Integriert"),
    "Testing": _("Umgesetzt"),
    "ReadyForRelease": _("Bereit für Release"),
    "Closed": _("Geschlossen"),
}


class SupportCase(models.Model):
    """A support request, bug report or feature request worked out from one source (ADR 0057).

    Started by a click on a source (a mail, an upload, an Outline document). The skill
    ``support-case`` writes nothing: code copies its result into these fields (assessment,
    answer draft, first version of an Agira issue), and never over an edit of the person. The
    person refines the drafts here; a read-only code research can add the cause and the places in
    the code. Nothing leaves Jeeves from here: the issue and the answer draft become proposals
    (category C) that the person approves like every other write.
    """

    class Status(models.TextChoices):
        ANALYSING = "analysing", _("Wird ausgearbeitet")
        READY = "ready", _("Ausgearbeitet")
        FAILED = "failed", _("Fehlgeschlagen")
        CLOSED = "closed", _("Abgeschlossen")

    class Assessment(models.TextChoices):
        NONE = "", _("–")
        BUG = "bug", _("Fehler")
        QUESTION = "question", _("Bedienfrage")
        FEATURE = "feature", _("Wunsch / Feature")
        OTHER = "other", _("Sonstiges")

    class Research(models.TextChoices):
        NONE = "", _("Keine")
        RUNNING = "running", _("Läuft")
        DONE = "done", _("Fertig")
        UNCLEAR = "unclear", _("Ohne klares Ergebnis")
        FAILED = "failed", _("Fehlgeschlagen")

    class Origin(models.TextChoices):
        SOURCE = "source", _("An einer Quelle")
        APP = "app", _("Im Support-Bereich")
        CHAT = "chat", _("Aus dem Claude-Chat")
        SENTRY = "sentry", _("Aus einem Sentry-Fehler")

    class AgiraOrigin(models.TextChoices):
        NONE = "", _("–")
        CREATED = "created", _("Aus diesem Fall angelegt")
        LINKED = "linked", _("Von dir verknüpft")

    OPEN = (Status.ANALYSING, Status.READY, Status.FAILED)
    # Files a case started in the support area may carry (screenshots, logs, the customer's mail).
    MAX_FILES = 5

    # Empty for a case started directly in the support area (ADR 0078); then ``request_text``
    # is the request, and ``source_title`` a short title code takes from its first line.
    source_urn = models.CharField(_("Quelle"), max_length=200, db_index=True, blank=True)
    source_title = models.CharField(_("Titel der Quelle"), max_length=300, blank=True)
    origin = models.CharField(
        _("Angelegt"), max_length=10, choices=Origin.choices, default=Origin.SOURCE
    )
    # The question or problem as the person wrote or pasted it; never changed afterwards.
    request_text = models.TextField(_("Frage / Problem"), blank=True)
    # References the person gave: stored uploads (URNs), a matter, an Agira item number.
    upload_urns = models.JSONField(default=list, blank=True)
    matter_urn = models.CharField(_("Vorgang"), max_length=200, blank=True)
    agira_item = models.PositiveIntegerField(_("Agira-Issue"), null=True, blank=True)
    # The Sentry short id of a case taken over from a Sentry analysis (ADR 0093); one open case
    # per Sentry issue.
    sentry_issue = models.CharField(_("Sentry-Fehler"), max_length=100, blank=True, db_index=True)
    # The person asked for the code research together with the take-over: code starts it once,
    # right after the first analysis (ADR 0093). Cleared when it starts or cannot start.
    research_on_ready = models.BooleanField(default=False)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.ANALYSING
    )
    # Why the analysis gave nothing usable, as a code (metadata only, never model text).
    error_type = models.CharField(max_length=100, blank=True)
    assessment = models.CharField(
        _("Einschätzung"), max_length=10, choices=Assessment.choices, blank=True, default=""
    )
    product = models.CharField(_("Produkt"), max_length=100, blank=True)
    summary = models.TextField(_("Zusammenfassung"), blank=True)
    related = models.TextField(_("Ähnliche Issues und Lösungen"), blank=True)
    answer_text = models.TextField(_("Antwortentwurf"), blank=True)
    issue_title = models.CharField(_("Issue-Titel"), max_length=200, blank=True)
    issue_description = models.TextField(_("Issue-Beschreibung"), blank=True)
    code_question = models.TextField(_("Frage an die Code-Recherche"), blank=True)
    research_recommended = models.BooleanField(_("Code-Recherche empfohlen"), default=False)
    research = models.CharField(
        _("Code-Recherche"), max_length=10, choices=Research.choices, blank=True, default=""
    )
    research_repo = models.CharField(_("Repository"), max_length=200, blank=True)
    # Structured result of the code research (answer, cause, locations, confidence, open
    # questions), or ``{}``. Written by code from the validated session output.
    research_result = models.JSONField(default=dict, blank=True)
    research_error = models.CharField(max_length=100, blank=True)
    # How the last research session went, for the person's diagnosis (ADR 0085): its end, turns,
    # refused tool calls, schema errors and closing text. Shown on the case, never audited.
    research_diagnostics = models.JSONField(default=dict, blank=True)
    analysis_task_urn = models.CharField(max_length=200, blank=True)
    research_task_urn = models.CharField(max_length=200, blank=True)
    issue_proposal_urn = models.CharField(max_length=200, blank=True)
    answer_proposal_urn = models.CharField(max_length=200, blank=True)
    # The case's own Agira issue (ADR 0097): the one its issue proposal created (read by code
    # from the executed action's output) or one the person linked. Its status is read only by
    # ``jeeves.orchestration.support_agira`` through Agira's read tool ``get_item``.
    agira_issue = models.PositiveIntegerField(_("Agira-Issue des Falls"), null=True, blank=True)
    agira_issue_origin = models.CharField(
        max_length=10, choices=AgiraOrigin.choices, blank=True, default=""
    )
    # Or its GitHub issue (ADR 0106), ``owner/repo#number``, read by code from the executed
    # ``create_issue`` action's output; its state comes from the synced context (ADR 0105).
    github_issue = models.CharField(_("GitHub-Issue des Falls"), max_length=200, blank=True)
    github_issue_url = models.URLField(_("Link zum GitHub-Issue"), max_length=500, blank=True)
    agira_title = models.CharField(_("Titel in Agira"), max_length=300, blank=True)
    agira_status = models.CharField(_("Status in Agira"), max_length=20, blank=True)
    # When Jeeves first saw the current status; Agira's own last change.
    agira_status_since = models.DateTimeField(null=True, blank=True)
    agira_updated_at = models.DateTimeField(null=True, blank=True)
    agira_checked_at = models.DateTimeField(null=True, blank=True)
    # Why the last read gave nothing, as a code (metadata only); the last status stays.
    agira_error = models.CharField(max_length=40, blank=True)
    # Status changes as Jeeves saw them: ``[{"status": ..., "at": iso}]``, newest last, capped.
    agira_history = models.JSONField(default=list, blank=True)
    analysed_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Support-Fall")
        verbose_name_plural = _("Support-Fälle")
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "support", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN

    @property
    def is_mail(self) -> bool:
        return self.source_urn.startswith("jeeves:mail:")

    @property
    def title(self) -> str:
        return self.issue_title or self.source_title or self.source_urn

    @property
    def tracked_item(self) -> int | None:
        """The Agira issue whose status the case follows: its own, else the person's reference."""
        return self.agira_issue or self.agira_item

    @property
    def agira_status_label(self) -> str:
        return str(AGIRA_STATUS_LABELS.get(self.agira_status, self.agira_status))


class SupportCaseMessage(models.Model):
    """One turn of the conversation on a support case (ADR 0078): the person's follow-up
    question, or Jeeves' reply to it. Jeeves' text is the ``reply`` field of a ``support-case``
    run, copied by code; shown escaped like all model text."""

    class Role(models.TextChoices):
        PERSON = "person", _("Du")
        JEEVES = "jeeves", _("Jeeves")

    case = models.ForeignKey(SupportCase, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=10, choices=Role.choices)
    text = models.TextField()
    # The analysis task the question started (person) or that wrote the reply (Jeeves).
    task_urn = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Nachricht am Support-Fall")
        verbose_name_plural = _("Nachrichten am Support-Fall")
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return f"{self.get_role_display()}: {self.text[:60]}"


class InfoAcknowledgement(models.Model):
    """A mail sorted as information that the person has looked at (ADR 0062).

    The "Info" list on the dashboard is built from the triage runs (kind ``info``); this row is
    the only state it keeps: the person took note, or took note and started a follow-up (a todo,
    another skill on the mail). Info never counts towards "Braucht dich". Deleting the row puts
    the mail back on the list; what a follow-up started stays.
    """

    class Outcome(models.TextChoices):
        SEEN = "seen", _("Zur Kenntnis genommen")
        TODO = "todo", _("Aufgabe angelegt")
        RECLASSIFIED = "reclassified", _("Anders eingeordnet")

    mail_urn = models.CharField(_("Mail"), max_length=200)
    outcome = models.CharField(
        _("Ergebnis"), max_length=12, choices=Outcome.choices, default=Outcome.SEEN
    )
    # What the follow-up started: the todo or the task, empty for "seen".
    follow_up_urn = models.CharField(_("Folgeaktion"), max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    acknowledged_at = models.DateTimeField(_("Am"), auto_now_add=True)

    class Meta:
        verbose_name = _("Info zur Kenntnis")
        verbose_name_plural = _("Infos zur Kenntnis")
        ordering = ["-acknowledged_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "mail_urn"], name="info_acknowledged_once"
            )
        ]

    def __str__(self) -> str:
        return f"{self.mail_urn} ({self.outcome})"


class SkillChat(models.Model):
    """A conversation in the Studio that turns a description into a skill draft (ADR 0068).

    The person describes a skill; the skill ``author-skill`` answers with questions or with a
    draft. It writes nothing: code stores its questions here and its files as a ``SkillDraft``
    (the same drafts the MCP server saves), checked by the linter and by
    ``jeeves.skills.catalogue.review``. Only the person's click in the app accepts the draft.
    One model call per round; rounds are counted and capped.
    """

    class Status(models.TextChoices):
        THINKING = "thinking", _("Jeeves denkt nach")
        QUESTIONS = "questions", _("Rückfragen")
        DRAFTED = "drafted", _("Entwurf liegt vor")
        FAILED = "failed", _("Fehlgeschlagen")
        CLOSED = "closed", _("Abgeschlossen")

    OPEN = (Status.THINKING, Status.QUESTIONS, Status.DRAFTED, Status.FAILED)

    title = models.CharField(_("Titel"), max_length=200)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.THINKING
    )
    # Turns, oldest first: ``{"role": "person" | "jeeves", "text": str, "at": iso}``. Jeeves'
    # turns are its questions or its summary of a draft (shown escaped like all model text).
    turns = models.JSONField(default=list, blank=True)
    questions = models.JSONField(default=list, blank=True)
    draft = models.ForeignKey(
        "jeeves_skills.SkillDraft",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    hints = models.JSONField(default=list, blank=True)
    needs_code = models.BooleanField(_("Braucht Code"), default=False)
    code_needs = models.TextField(_("Was an Code fehlt"), blank=True)
    rounds = models.PositiveSmallIntegerField(default=0)
    repairs = models.PositiveSmallIntegerField(default=0)
    # Why a round gave nothing usable, as a code (metadata only, never model text).
    error_type = models.CharField(max_length=100, blank=True)
    task_urn = models.CharField(max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Skill-Gespräch")
        verbose_name_plural = _("Skill-Gespräche")
        ordering = ["-updated_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "skillchat", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN


class HealthCheck(models.Model):
    """Last result of one health check of Jeeves itself (ADR 0081).

    Written only by ``jeeves.orchestration.health`` in the worker, read by the dashboard and
    the control room, so a page view never probes a host. One row per check key (a mailbox, a
    connection, a schedule); a check that is no longer reported is removed. Text is built by
    code from codes and counts, never from content.
    """

    class State(models.TextChoices):
        OK = "ok", _("In Ordnung")
        WARN = "warn", _("Hinweis")
        ERROR = "error", _("Störung")

    key = models.CharField(max_length=120, unique=True)
    label = models.CharField(_("Prüfung"), max_length=120)
    state = models.CharField(_("Zustand"), max_length=5, choices=State.choices)
    reason = models.CharField(_("Befund"), max_length=200, blank=True)
    detail = models.CharField(_("Details"), max_length=300, blank=True)
    url = models.CharField(_("Link"), max_length=500, blank=True)
    # When the check entered its current state; ``checked_at`` is the last run.
    since = models.DateTimeField()
    checked_at = models.DateTimeField()

    class Meta:
        verbose_name = _("Gesundheitsprüfung")
        verbose_name_plural = _("Gesundheitsprüfungen")
        ordering = ["key"]

    def __str__(self) -> str:
        return f"{self.label}: {self.state}"


class Briefing(models.Model):
    """The morning briefing of one day (ADR 0080).

    Built by code (``jeeves.orchestration.briefing``) from what the dashboard already shows, no
    model call. ``content`` is a snapshot of that morning: titles, counts and app paths, never
    mail bodies. The mail to Christian himself goes out at most once per day; a failed mail is
    never retried.
    """

    class Mail(models.TextChoices):
        NONE = "", _("–")
        SENDING = "sending", _("Wird gesendet")
        SENT = "sent", _("Gesendet")
        FAILED = "failed", _("Fehlgeschlagen")
        PAUSED = "paused", _("Angehalten (Not-Aus)")
        OFF = "off", _("Nicht eingerichtet")

    day = models.DateField(_("Tag"))
    content = models.JSONField(_("Inhalt"), default=dict)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(_("Erstellt"))
    read_at = models.DateTimeField(_("Gelesen"), null=True, blank=True)
    mail_status = models.CharField(
        _("Mail"), max_length=8, choices=Mail.choices, blank=True, default=""
    )
    # A short code (exception type, Graph status, tool gate reason), never mail content.
    mail_error = models.CharField(max_length=100, blank=True)
    mail_subject = models.CharField(max_length=255, blank=True)
    mail_from = models.EmailField(blank=True)
    mailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Morgen-Briefing")
        verbose_name_plural = _("Morgen-Briefings")
        ordering = ["-day", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["on_behalf_of", "day"], name="briefing_once_a_day")
        ]

    def __str__(self) -> str:
        return f"{self.day:%Y-%m-%d}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "briefing", str(self.pk))


class PushSettings(models.Model):
    """What the person wants pushed to their devices, and when not (ADR 0082).

    Changed only by the person in the app. ``baseline_at`` is set by the first push run:
    whatever already waited then is recorded without a push, like the first mailbox sync.
    """

    on_behalf_of = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    needs = models.BooleanField(_("Neu unter „Braucht dich“"), default=True)
    health = models.BooleanField(_("Störungen von Jeeves selbst"), default=True)
    due = models.BooleanField(_("Fällige Wiedervorlagen und Nachfassen"), default=True)
    # Problems Home Assistant reports in the house (ADR 0100).
    house = models.BooleanField(_("Störungen im Haus"), default=True)
    # The person's own todo text on the lock screen; off by default.
    show_titles = models.BooleanField(_("Titel von Aufgaben zeigen"), default=False)
    # Quiet hours in Europe/Berlin; both empty means none. May span midnight (22:00–07:00).
    quiet_from = models.TimeField(_("Ruhezeit von"), null=True, blank=True)
    quiet_until = models.TimeField(_("Ruhezeit bis"), null=True, blank=True)
    baseline_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Push-Einstellungen")
        verbose_name_plural = _("Push-Einstellungen")

    def __str__(self) -> str:
        return str(self.on_behalf_of)


class PushSubscription(models.Model):
    """One device (browser) that receives pushes (ADR 0082).

    Endpoint and keys come from the browser; ``label`` is built by code from the user agent.
    A subscription the push service reports as gone (404/410) is deleted.
    """

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    endpoint = models.CharField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=120)
    auth = models.CharField(max_length=40)
    label = models.CharField(_("Gerät"), max_length=80, blank=True)
    created_at = models.DateTimeField(_("Eingerichtet"), auto_now_add=True)
    last_sent_at = models.DateTimeField(_("Zuletzt gesendet"), null=True, blank=True)
    failures = models.PositiveIntegerField(default=0)
    # A short code (HTTP status), never content.
    last_error = models.CharField(max_length=40, blank=True)

    class Meta:
        verbose_name = _("Push-Gerät")
        verbose_name_plural = _("Push-Geräte")
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return self.label or str(self.pk)


class PushItem(models.Model):
    """One thing Jeeves has decided about pushing, at most once per key (ADR 0082).

    The key names the case and its moment (a proposal, a notice since it was raised, a todo
    for one due date), so the same case is never pushed twice and a case that comes back is.
    """

    class State(models.TextChoices):
        SENT = "sent", _("Gesendet")
        BASELINE = "baseline", _("Schon vorhanden")
        SKIPPED = "skipped", _("Nicht gesendet")

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    kind = models.CharField(max_length=10)
    key = models.CharField(max_length=120)
    state = models.CharField(max_length=8, choices=State.choices)
    # Why it was not sent (paused, off, no_device), a short code.
    reason = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = _("Push-Eintrag")
        verbose_name_plural = _("Push-Einträge")
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["on_behalf_of", "key"], name="push_item_once")
        ]

    def __str__(self) -> str:
        return self.key


class WebResearch(models.Model):
    """A web research Christian started (ADR 0087): his question and limits, and the report.

    The agent ``web-research`` does the rounds; code copies the report of its last
    ``research-report`` run into these fields once the task ends. Nothing leaves Jeeves from
    here by itself: a mail, an Agira issue, a todo or archiving in the context start only by the
    person's click, each the usual way (proposal, ``todos.capture``, ``jeeves.context``).
    """

    class Status(models.TextChoices):
        RUNNING = "running", _("Läuft")
        READY = "ready", _("Fertig")
        FAILED = "failed", _("Fehlgeschlagen")

    question = models.TextField(_("Frage"))
    guiding_questions = models.JSONField(default=list, blank=True)
    instructions = models.TextField(_("Hinweise zum Bericht"), blank=True)
    urls = models.JSONField(default=list, blank=True)
    allowed_domains = models.JSONField(default=list, blank=True)
    blocked_domains = models.JSONField(default=list, blank=True)
    # Background the person gave (ADR 0088): free text, a matter, sources from the context.
    background = models.TextField(_("Hintergrund"), blank=True)
    matter_urn = models.CharField(_("Vorgang"), max_length=200, blank=True)
    source_urns = models.JSONField(default=list, blank=True)
    max_rounds = models.PositiveSmallIntegerField(_("Runden"), default=4)
    pages_per_round = models.PositiveSmallIntegerField(_("Seiten je Runde"), default=4)
    contexts = models.JSONField(default=list, blank=True)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.RUNNING
    )
    # Why the research ended without a report, as a code (metadata only, never model text).
    error_type = models.CharField(max_length=100, blank=True)
    # The report run ended "unclear": the findings did not answer the question well.
    unclear = models.BooleanField(default=False)
    title = models.CharField(_("Titel"), max_length=200, blank=True)
    answer = models.TextField(_("Antwort"), blank=True)
    report = models.TextField(_("Bericht"), blank=True)
    open_questions = models.JSONField(default=list, blank=True)
    task_urn = models.CharField(max_length=200, blank=True, db_index=True)
    cost_eur = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    archived_at = models.DateTimeField(null=True, blank=True)
    todo_urn = models.CharField(max_length=200, blank=True)
    issue_proposal_urn = models.CharField(max_length=200, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Web-Recherche")
        verbose_name_plural = _("Web-Recherchen")
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.display_title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "research", str(self.pk))

    @property
    def display_title(self) -> str:
        return self.title or " ".join(self.question.split())[:120]


class EnergyReport(models.Model):
    """Electricity of one month, read from Home Assistant (ADR 0100).

    Built by code (``jeeves.orchestration.house``) from the recorder's monthly statistics of
    the configured meters, priced with the price helpers' values at build time (no base fee).
    One row per month; rebuilding replaces it. Kept in the context with the label ``privat``.
    """

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    month = models.DateField(_("Monat"))
    import_kwh = models.DecimalField(_("Netzbezug (kWh)"), max_digits=12, decimal_places=3)
    export_kwh = models.DecimalField(
        _("Einspeisung (kWh)"), max_digits=12, decimal_places=3, null=True, blank=True
    )
    price_import = models.DecimalField(
        _("Preis Bezug (€/kWh)"), max_digits=8, decimal_places=4, null=True, blank=True
    )
    price_export = models.DecimalField(
        _("Vergütung (€/kWh)"), max_digits=8, decimal_places=4, null=True, blank=True
    )
    cost = models.DecimalField(_("Kosten (€)"), max_digits=10, decimal_places=2, null=True)
    credit = models.DecimalField(_("Vergütung (€)"), max_digits=10, decimal_places=2, null=True)
    # Entity ids used and the comparison months (kWh as strings); never anything else.
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(_("Erstellt"))

    class Meta:
        verbose_name = _("Energiebericht")
        verbose_name_plural = _("Energieberichte")
        ordering = ["-month"]
        constraints = [
            models.UniqueConstraint(fields=["on_behalf_of", "month"], name="energy_report_once")
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "energy-report", f"{self.month:%Y-%m}")

    @property
    def title(self) -> str:
        from django.utils import formats

        return _("Energiebericht %(month)s") % {"month": formats.date_format(self.month, "F Y")}

    @property
    def balance(self):
        """Cost minus feed-in credit, when the cost is known."""
        if self.cost is None:
            return None
        return self.cost - (self.credit or 0)

    def comparison(self, key: str) -> dict:
        from decimal import Decimal

        other = (self.data or {}).get(key) or {}
        result = {}
        for name in ("import", "export"):
            value = other.get(name)
            result[name] = Decimal(value) if isinstance(value, str) else None
        return result

    @property
    def previous_month(self) -> dict:
        return self.comparison("previous_month")

    @property
    def last_year(self) -> dict:
        return self.comparison("last_year")


class ResultTake(models.Model):
    """One point of a skill's result on a matter that a person took over by a click (ADR 0103):
    a todo from the analysis's ``todos`` or a support case from its ``problems``. At most once
    per run, list and position, so a second click (or "alle") never makes a duplicate."""

    class Kind(models.TextChoices):
        TODO = "todo", _("Aufgabe")
        SUPPORT = "support", _("Support-Fall")

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    matter_urn = models.CharField(max_length=100, db_index=True)
    run_urn = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    position = models.PositiveSmallIntegerField()
    # What the click made: the todo's or support case's URN.
    target_urn = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Übernommener Punkt")
        verbose_name_plural = _("Übernommene Punkte")
        ordering = ["run_urn", "kind", "position"]
        constraints = [
            models.UniqueConstraint(fields=["run_urn", "kind", "position"], name="result_take_once")
        ]

    def __str__(self) -> str:
        return f"{self.run_urn} {self.kind} #{self.position}"


class CaseBrief(models.Model):
    """A case Christian starts himself, without a mail, file or todo (ADR 0110): his
    instructions, the files he gave and the context labels he picked. The case worker works it
    like any other case; this row is its subject (``jeeves:case:<id>``) and the page that shows
    its case file. Nothing here is model output."""

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    title = models.CharField(_("Titel"), max_length=200)
    text = models.TextField(_("Auftrag"))
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    # The files the person gave: ``{"urn": "jeeves:upload:<id>", "name": …}``, stored the usual
    # way (``jeeves.storage.service.store``).
    uploads = models.JSONField(default=list, blank=True)
    task_urn = models.CharField(max_length=200, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Fall")
        verbose_name_plural = _("Fälle")
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "case", str(self.pk))


class Decision(models.Model):
    """What became of one proposal, by skill and version (ADR 0116). One row per proposal,
    rebuilt by code (``jeeves.orchestration.decisions``) from proposals, runs and the audit log;
    rebuilding the same period gives the same rows. Metadata only: edited argument names, never
    their values."""

    class Outcome(models.TextChoices):
        APPROVED = "approved", _("Unverändert freigegeben")
        EDITED = "edited", _("Nach Änderung freigegeben")
        REJECTED = "rejected", _("Abgelehnt")
        BY_RULE = "by_rule", _("Per Regel freigegeben")
        EXPIRED = "expired", _("Abgelaufen")
        DISMISSED = "dismissed", _("Unklar, erledigt")
        FOLDED = "folded", _("Zusammengeführt")

    class Execution(models.TextChoices):
        NONE = "", _("Nicht ausgeführt")
        OK = "ok", _("Ausgeführt")
        FAILED = "failed", _("Ausführung fehlgeschlagen")

    proposal = models.OneToOneField(
        "jeeves_approvals.Proposal", on_delete=models.CASCADE, related_name="decision"
    )
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    skill = models.CharField(_("Skill/Agent"), max_length=64, db_index=True)
    # Empty when the run is gone or never recorded a version: shown as "unbekannt".
    version = models.CharField(_("Version"), max_length=16, blank=True)
    run_urn = models.CharField(_("Lauf"), max_length=200, blank=True)
    task_urn = models.CharField(_("Auftrag"), max_length=200, blank=True)
    link_known = models.BooleanField(_("Lauf und Version bekannt"), default=False)
    category = models.CharField(_("Kategorie"), max_length=1)
    outcome = models.CharField(_("Entscheidung"), max_length=10, choices=Outcome.choices)
    execution = models.CharField(
        _("Ausführung"), max_length=10, choices=Execution.choices, blank=True
    )
    edited_fields = models.JSONField(_("Geänderte Felder"), default=list, blank=True)
    proposed_at = models.DateTimeField(_("Vorgeschlagen"), db_index=True)
    decided_at = models.DateTimeField(_("Entschieden"), null=True, blank=True)

    class Meta:
        verbose_name = _("Entscheidung")
        verbose_name_plural = _("Entscheidungen")
        ordering = ["-proposed_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.skill}@{self.version or '?'} {self.outcome}"


class ContributionBaseline(models.Model):
    """A person's own estimate for one skill (ADR 0117): how long the work takes by hand and
    how long reviewing Jeeves' proposal takes. Only the person enters it; without it the
    contribution report shows no time estimate."""

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    skill = models.CharField(_("Skill/Agent"), max_length=64)
    manual_minutes = models.PositiveIntegerField(_("Von Hand (Minuten)"))
    review_minutes = models.PositiveIntegerField(_("Prüfen (Minuten)"), default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Zeitannahme")
        verbose_name_plural = _("Zeitannahmen")
        ordering = ["skill"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "skill"], name="contribution_baseline_once_per_skill"
            )
        ]

    def __str__(self) -> str:
        return f"{self.skill}: {self.manual_minutes}/{self.review_minutes} min"


class RuleSimulation(models.Model):
    """A preview of a candidate rule set for one skill against stored runs (ADR 0118).

    Bound to the candidate and to the active rules it was computed against: once either
    changes, the preview is stale and must be computed again. Activating rules stays where
    it is (admin, support rules); nothing here changes an active rule."""

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    skill = models.CharField(_("Skill"), max_length=64)
    days = models.PositiveSmallIntegerField(_("Zeitraum (Tage)"))
    candidate = models.JSONField(_("Kandidat"), default=list)
    candidate_hash = models.CharField(max_length=64)
    active_hash = models.CharField(max_length=64)
    result = models.JSONField(_("Ergebnis"), default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Regel-Simulation")
        verbose_name_plural = _("Regel-Simulationen")
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.skill} ({self.days} d)"


class Commitment(models.Model):
    """A promise (ADR 0119): who owes what to whom, entered or confirmed by the person.

    ``mine`` is something Christian promised ("Von mir zugesagt"), ``theirs`` something he waits
    for ("Warte auf andere"). Only the person changes its status; a reply to a mail never
    fulfils it. Christian's own next step stays a ``Todo``; a sent mail that is already followed
    up (``SentMail``) is linked, so it is not reminded of twice."""

    class Direction(models.TextChoices):
        MINE = "mine", _("Von mir zugesagt")
        THEIRS = "theirs", _("Warte auf andere")

    class Status(models.TextChoices):
        UNCONFIRMED = "unconfirmed", _("Unbestätigt")
        CONFIRMED = "confirmed", _("Bestätigt")
        DONE = "done", _("Erfüllt")
        CANCELLED = "cancelled", _("Entfallen")

    OPEN = (Status.UNCONFIRMED, Status.CONFIRMED)

    direction = models.CharField(_("Richtung"), max_length=6, choices=Direction.choices)
    what = models.CharField(_("Was"), max_length=300)
    counterparty = models.CharField(_("Wer"), max_length=200)
    due_on = models.DateField(_("Fällig am"), null=True, blank=True)
    status = models.CharField(
        _("Status"),
        max_length=12,
        choices=Status.choices,
        default=Status.CONFIRMED,
        db_index=True,
    )
    note = models.TextField(_("Notiz"), blank=True)
    # Where the promise was made (a mail, a file, a matter), by URN; never copied.
    source_urn = models.CharField(_("Quelle"), max_length=200, blank=True)
    matter = models.ForeignKey(
        "jeeves_context.Matter",
        verbose_name=_("Vorgang"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commitments",
    )
    sent_mail = models.ForeignKey(
        "jeeves_connections.SentMail",
        verbose_name=_("Nachfassen"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commitments",
    )
    todo = models.ForeignKey(
        Todo,
        verbose_name=_("Aufgabe"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="commitments",
    )
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Zusage")
        verbose_name_plural = _("Zusagen")
        ordering = [models.F("due_on").asc(nulls_last=True), "-created_at", "-pk"]

    def __str__(self) -> str:
        return self.what

    @property
    def urn(self) -> URN:
        return URN("jeeves", "commitment", str(self.pk))

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN

    @property
    def overdue(self) -> bool:
        return bool(self.due_on and self.is_open and self.due_on < timezone.localdate())


class CommitmentEvent(models.Model):
    """One step in a commitment's history: who changed what, when. Never edited."""

    commitment = models.ForeignKey(Commitment, on_delete=models.CASCADE, related_name="events")
    action = models.CharField(max_length=20)
    from_status = models.CharField(max_length=12, blank=True)
    to_status = models.CharField(max_length=12, blank=True)
    from_due = models.DateField(null=True, blank=True)
    to_due = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True)
    by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+"
    )
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Zusage-Verlauf")
        verbose_name_plural = _("Zusage-Verlauf")
        ordering = ["at", "pk"]

    def __str__(self) -> str:
        return f"{self.commitment_id} {self.action}"


class CommitmentCandidate(models.Model):
    """A promise a skill found in a mail (ADR 0120): a suggestion only. Nothing reads it for
    a reminder, a mail or the briefing; only the person's click turns it into a
    ``Commitment`` (confirmed, edited, linked to an existing one) or dismisses it.

    The quote is checked by code against the mail, the date resolved by code against the
    mail's date in Europe/Berlin; the model only names the time words."""

    class Status(models.TextChoices):
        SUGGESTED = "suggested", _("Vorgeschlagen")
        CONFIRMED = "confirmed", _("Unverändert übernommen")
        EDITED = "edited", _("Geändert übernommen")
        LINKED = "linked", _("Mit Zusage verknüpft")
        DISMISSED = "dismissed", _("Verworfen")

    class DateState(models.TextChoices):
        NONE = "none", _("Ohne Datum")
        RESOLVED = "resolved", _("Datum erkannt")
        AMBIGUOUS = "ambiguous", _("Datum unklar")

    source_urn = models.CharField(_("Quelle"), max_length=200, db_index=True)
    # The mail thread, so a promise quoted again in a reply is not suggested twice.
    thread = models.CharField(max_length=300, blank=True)
    message_at = models.DateTimeField(_("Datum der Mail"), null=True, blank=True)
    run_urn = models.CharField(max_length=200, blank=True)
    direction = models.CharField(_("Richtung"), max_length=6, choices=Commitment.Direction.choices)
    responsible = models.CharField(_("Wer schuldet"), max_length=12)
    counterparty = models.CharField(_("Wer"), max_length=200, blank=True)
    what = models.CharField(_("Was"), max_length=300)
    quote = models.TextField(_("Zitat"))
    quote_found = models.BooleanField(_("Zitat in der Mail gefunden"), default=False)
    date_expression = models.CharField(_("Zeitangabe"), max_length=100, blank=True)
    due_on = models.DateField(_("Fällig am"), null=True, blank=True)
    date_state = models.CharField(max_length=10, choices=DateState.choices)
    uncertainty = models.CharField(_("Unsicherheit"), max_length=300, blank=True)
    review_reasons = models.JSONField(_("Zu prüfen, weil"), default=list, blank=True)
    key = models.CharField(max_length=64)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.SUGGESTED
    )
    commitment = models.ForeignKey(
        Commitment, null=True, blank=True, on_delete=models.SET_NULL, related_name="candidates"
    )
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Zusage-Vorschlag")
        verbose_name_plural = _("Zusage-Vorschläge")
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "key"], name="commitment_candidate_once"
            )
        ]

    def __str__(self) -> str:
        return self.what

    @property
    def needs_review(self) -> bool:
        return bool(self.review_reasons)

    REVIEW_TEXTS = {
        "date": _("Zeitangabe unklar"),
        "party": _("unklar, wer es schuldet"),
        "direction": _("Richtung widersprüchlich"),
        "uncertain": _("unsicher"),
        "quote": _("Zitat nicht in der Mail gefunden"),
        "counterparty": _("Gegenüber fehlt"),
    }

    @property
    def review_texts(self) -> list[str]:
        return [str(self.REVIEW_TEXTS.get(r, r)) for r in self.review_reasons]

    @property
    def source_path(self) -> str:
        """Where the person opens the mail the promise was found in."""
        from django.urls import reverse

        kind, _, pk = self.source_urn.rpartition(":")
        if kind == "jeeves:sent_mail":
            return reverse("web:follow_ups") + f"#gesendet-{pk}"
        return reverse("web:source", args=[self.source_urn])


class DayPlanSettings(models.Model):
    """The person's working hours for the day plan (ADR 0121): one row per person.

    ``focus_periods`` are times of the day ("09:00-11:00, 14:00-15:00") whose free time the
    plan fills first. ``workdays`` holds ISO weekday digits (1 = Monday)."""

    on_behalf_of = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    # Defaults are ``time`` objects, not strings: an unsaved row (no settings yet) is used as
    # is by the day plan, and ``"09:00"`` would only become a time on a round trip through
    # the database.
    work_start = models.TimeField(_("Arbeitsbeginn"), default=datetime.time(9, 0))
    work_end = models.TimeField(_("Arbeitsende"), default=datetime.time(17, 0))
    workdays = models.CharField(_("Arbeitstage"), max_length=7, default="12345")
    buffer_minutes = models.PositiveSmallIntegerField(_("Puffer (Minuten)"), default=10)
    focus_periods = models.CharField(_("Fokuszeiten"), max_length=200, blank=True)
    min_chunk_minutes = models.PositiveSmallIntegerField(_("Kleinstes Stück (Minuten)"), default=30)

    class Meta:
        verbose_name = _("Tagesplan-Einstellung")
        verbose_name_plural = _("Tagesplan-Einstellungen")

    def __str__(self) -> str:
        return f"{self.work_start:%H:%M}-{self.work_end:%H:%M}"


class DayPlanPin(models.Model):
    """A time block the person fixed for a todo on one day (ADR 0121). A recalculation plans
    around it and never moves it; only the person changes or removes it."""

    day = models.DateField(_("Tag"))
    todo = models.ForeignKey(
        Todo, verbose_name=_("Aufgabe"), on_delete=models.CASCADE, related_name="pins"
    )
    starts_at = models.DateTimeField(_("Beginn"))
    ends_at = models.DateTimeField(_("Ende"))
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Festgelegter Block")
        verbose_name_plural = _("Festgelegte Blöcke")
        ordering = ["starts_at", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["day", "todo"], name="day_plan_pin_once"),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")), name="day_plan_pin_order"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.day} {self.todo_id}"


class Meeting(models.Model):
    """An appointment the person linked to a matter or to contacts (ADR 0123).

    A copy of the appointment's metadata from the calendar snapshot (title, times, private),
    so preparation and notes outlive the snapshot, which drops past appointments. The link is
    always the person's: participants and bodies are never read (ADR 0049), contacts are only
    what the person typed."""

    source = models.CharField(_("Quelle"), max_length=64)
    calendar = models.CharField(_("Kalender"), max_length=254)
    external_id = models.CharField(max_length=512)
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    starts_at = models.DateTimeField(_("Beginn"))
    ends_at = models.DateTimeField(_("Ende"))
    private = models.BooleanField(_("Privat"), default=False)
    matter = models.ForeignKey(
        "jeeves_context.Matter",
        verbose_name=_("Vorgang"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="meetings",
    )
    contacts = models.JSONField(_("Kontakte"), default=list, blank=True)
    notes = models.TextField(_("Notizen"), blank=True)
    transcript_urn = models.CharField(_("Mitschrift"), max_length=200, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Besprechung")
        verbose_name_plural = _("Besprechungen")
        ordering = ["-starts_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "source", "calendar", "external_id"],
                name="meeting_once_per_event",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "meeting", str(self.pk))


class MeetingPoint(models.Model):
    """One point drafted by code from the notes of a meeting (ADR 0123): a decision, a task or
    a promise. ``key`` is a hash of the point's text, unique per meeting and kind, so processing
    the notes again never makes a second point, and a point is taken over at most once."""

    class Kind(models.TextChoices):
        DECISION = "decision", _("Entscheidung")
        TODO = "todo", _("Aufgabe")
        PROMISE = "promise", _("Zusage")

    class Status(models.TextChoices):
        DRAFT = "draft", _("Entwurf")
        TAKEN = "taken", _("Übernommen")
        DISMISSED = "dismissed", _("Verworfen")

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="points")
    kind = models.CharField(_("Art"), max_length=10, choices=Kind.choices)
    key = models.CharField(max_length=64)
    text = models.CharField(_("Text"), max_length=500)
    who = models.CharField(_("Wer"), max_length=200, blank=True)
    due_on = models.DateField(_("Fällig am"), null=True, blank=True)
    direction = models.CharField(max_length=6, blank=True)
    position = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.DRAFT
    )
    target_urn = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Besprechungspunkt")
        verbose_name_plural = _("Besprechungspunkte")
        ordering = ["kind", "position", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["meeting", "kind", "key"], name="meeting_point_once")
        ]

    def __str__(self) -> str:
        return self.text


class Capture(models.Model):
    """One quick capture from a phone or the desktop (ADR 0124). ``capture_id`` is made when the
    form is shown and travels with every retry: a second submission with the same id returns
    the first result instead of creating a second item."""

    class Kind(models.TextChoices):
        TODO = "todo", _("Aufgabe")
        NOTE = "note", _("Notiz")
        MATTER = "matter", _("Vorgang")

    capture_id = models.UUIDField()
    kind = models.CharField(max_length=8, choices=Kind.choices)
    result_urn = models.CharField(max_length=200, blank=True)
    files = models.PositiveSmallIntegerField(default=0)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Erfassung")
        verbose_name_plural = _("Erfassungen")
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "capture_id"], name="capture_once_per_id"
            )
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.capture_id}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "capture", str(self.pk))


class WeeklyReviewSettings(models.Model):
    """How the person's weekly business review runs (ADR 0126): which weekday a reporting
    week starts on, and whether the worker creates the report by itself. The schedule can be
    switched on only after two reports were reviewed."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="weekly_review_settings"
    )
    week_starts_on = models.PositiveSmallIntegerField(_("Woche beginnt am"), default=0)
    scheduled = models.BooleanField(_("Automatisch erzeugen"), default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Einstellung Wochenbericht")
        verbose_name_plural = _("Einstellungen Wochenbericht")

    def __str__(self) -> str:
        return str(self.user)


class WeeklyReview(models.Model):
    """One weekly business review (ADR 0126): figures computed by code from stored rows and
    snapshots for one reporting week, kept as they were computed. Built only by
    ``jeeves.orchestration.weekly_review``; nothing is sent anywhere."""

    class Origin(models.TextChoices):
        MANUAL = "manual", _("Von Hand erzeugt")
        SCHEDULED = "scheduled", _("Vom Worker erzeugt")

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    week_start = models.DateField(_("Woche ab"))
    week_end = models.DateField(_("Woche bis (ausschließlich)"))
    figures = models.JSONField(default=dict)
    previous = models.JSONField(default=dict)
    origin = models.CharField(max_length=10, choices=Origin.choices)
    generated_at = models.DateTimeField()
    reviewed_at = models.DateTimeField(_("Durchgesehen am"), null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        verbose_name = _("Wochenbericht")
        verbose_name_plural = _("Wochenberichte")
        ordering = ["-week_start", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "week_start"], name="weekly_review_once_per_week"
            )
        ]

    def __str__(self) -> str:
        return f"{self.week_start:%d.%m.%Y}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "weekly-review", str(self.pk))


class WebsiteWeek(models.Model):
    """Totals of the person's own website for one reporting week, read from Umami (ADR 0143).
    Written only by ``jeeves.orchestration.website_stats``. ``read_at`` set: read completely
    after the week ended, never read again. Until then ``error_code`` says why, as a short code."""

    website_id = models.CharField(max_length=36)
    week_start = models.DateField(_("Woche ab"))
    figures = models.JSONField(default=dict)
    read_at = models.DateTimeField(_("Gelesen am"), null=True, blank=True)
    error_code = models.CharField(max_length=40, blank=True)

    class Meta:
        verbose_name = _("Homepage-Woche")
        verbose_name_plural = _("Homepage-Wochen")
        ordering = ["-week_start"]
        constraints = [
            models.UniqueConstraint(fields=["website_id", "week_start"], name="website_week_once")
        ]

    def __str__(self) -> str:
        return f"{self.week_start:%d.%m.%Y}"


class LearningSettings(models.Model):
    """The person's thresholds for rule suggestions (ADR 0127): how far back decisions count,
    how many comparable decisions a pattern needs and how many of them must be unchanged.
    Without a row the defaults from the settings apply; bounds are checked in
    ``jeeves.orchestration.learned_rules.configure``."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="learning_settings"
    )
    window_days = models.PositiveSmallIntegerField(_("Zeitraum in Tagen"))
    min_decisions = models.PositiveSmallIntegerField(_("Mindestens Entscheidungen"))
    min_agreement = models.PositiveSmallIntegerField(_("Mindestens gleich entschieden (%)"))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Einstellung Regelvorschläge")
        verbose_name_plural = _("Einstellungen Regelvorschläge")

    def __str__(self) -> str:
        return str(self.user)


class LearnedSuggestion(models.Model):
    """A rule suggested from repeated, consistent human decisions (ADR 0127).

    One row per pattern (skill, result field and value, contexts). Built only by
    ``jeeves.orchestration.learned_rules``: evidence by code from ``Decision`` rows, a candidate
    rule that only sets a category, a preview through the rule simulation. A rule is written
    only by the person's click, after the approval constraints are checked again; the rule set
    before it is kept, so reverting restores it for future runs."""

    class Status(models.TextChoices):
        OPEN = "open", _("Zu prüfen")
        ACCEPTED = "accepted", _("Übernommen")
        DECLINED = "declined", _("Abgelehnt")
        MUTED = "muted", _("Stummgeschaltet")
        REVERTED = "reverted", _("Zurückgenommen")

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    skill = models.CharField(_("Skill"), max_length=64)
    field = models.CharField(_("Merkmal"), max_length=100)
    value = models.CharField(_("Wert"), max_length=300)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    key = models.CharField(max_length=64)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.OPEN
    )
    evidence = models.JSONField(default=dict)
    evidence_hash = models.CharField(max_length=64)
    candidate = models.JSONField(_("Kandidat"), default=list)
    simulation = models.ForeignKey(
        "RuleSimulation", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    rule_id_created = models.PositiveIntegerField(null=True, blank=True)
    previous_rules = models.JSONField(_("Regeln vorher"), default=list, blank=True)
    muted_until = models.DateField(_("Stumm bis"), null=True, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Gelernter Vorschlag")
        verbose_name_plural = _("Gelernte Vorschläge")
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "key"], name="learned_suggestion_once_per_pattern"
            )
        ]

    def __str__(self) -> str:
        return f"{self.skill}: {self.field} = {self.value}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "learned-suggestion", str(self.pk))


class CapabilityGap(models.Model):
    """A user-confirmed group of observations about a possible missing capability (ADR 0130)."""

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    title = models.CharField(_("Titel"), max_length=160)
    normalized_title = models.CharField(max_length=480)
    merged_into = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="aliases"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["title", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "normalized_title"], name="capability_gap_per_owner_title"
            )
        ]

    def __str__(self):
        return self.title


class CapabilityObservation(models.Model):
    """A confirmed check, linked to its original task and case evidence."""

    gap = models.ForeignKey(CapabilityGap, on_delete=models.PROTECT, related_name="observations")
    task = models.OneToOneField(
        Task, on_delete=models.PROTECT, related_name="capability_observation"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.gap_id}/{self.task_id}"


class ImprovementProposal(models.Model):
    """A proposal for Jeeves itself, grounded in confirmed gap observations (ADR 0132)."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Entwurf")
        DISCUSS = "discuss", _("In Besprechung")
        DEFERRED = "deferred", _("Zurückgestellt")
        DECLINED = "declined", _("Abgelehnt")
        APPROVED = "approved", _("Für die Planung freigegeben")

    REVIEWABLE = (Status.DRAFT, Status.DISCUSS)

    gap = models.OneToOneField(CapabilityGap, on_delete=models.PROTECT, related_name="improvement")
    assessment = models.ForeignKey(Task, on_delete=models.PROTECT, null=True, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    title = models.CharField(_("Titel"), max_length=160)
    brief = models.TextField(_("Gewünschtes Ergebnis"), max_length=3000, blank=True)
    status = models.CharField(
        _("Status"), max_length=12, choices=Status.choices, default=Status.DRAFT
    )
    revision = models.PositiveIntegerField(default=1)
    # The owner's explicit roadmap ID (``J28``, ADR 0138). Blank means "not mapped".
    roadmap_id = models.CharField(_("Roadmap-ID"), max_length=3, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of", "roadmap_id"],
                condition=~models.Q(roadmap_id=""),
                name="improvement_roadmap_id_once",
            )
        ]

    def __str__(self):
        return self.title

    @property
    def urn(self):
        return URN("jeeves", "improvement", str(self.pk))


class ImprovementVerificationPlan(models.Model):
    """How the owner will check whether an improvement works. Local to Jeeves, never published.

    An absent row means "no plan". The revision is independent of the proposal's, so editing the
    plan never invalidates the review, publication or agent forms.
    """

    improvement = models.OneToOneField(
        ImprovementProposal, on_delete=models.PROTECT, related_name="verification_plan"
    )
    expected_outcome = models.TextField(_("Erwartetes Ergebnis"), max_length=2000)
    verification_check = models.TextField(_("Konkrete Prüfung"), max_length=2000)
    baseline = models.TextField(_("Ausgangswert"), max_length=2000)
    observation_window = models.CharField(_("Beobachtungszeitraum"), max_length=200)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"plan:{self.improvement_id}"


class ImprovementTracking(models.Model):
    """Last read metadata for a published improvement issue (ADR 0134)."""

    improvement = models.OneToOneField(
        ImprovementProposal, on_delete=models.PROTECT, related_name="tracking"
    )
    repo = models.CharField(max_length=200)
    number = models.PositiveIntegerField()
    state = models.CharField(max_length=10, blank=True)
    assignees = models.JSONField(default=list, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    attempted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error = models.CharField(max_length=40, blank=True)

    def __str__(self):
        return f"{self.repo}#{self.number}"


class ImprovementPullRequest(models.Model):
    """A same-repository pull request explicitly associated with an improvement."""

    tracking = models.ForeignKey(
        ImprovementTracking, on_delete=models.CASCADE, related_name="pull_requests"
    )
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=256, blank=True)
    state = models.CharField(max_length=10, blank=True)
    # Full merge commit SHA, kept only while GitHub confirms the PR as merged in the same repo.
    merge_sha = models.CharField(max_length=40, blank=True)
    # Deployment evidence: the pair that was compared, the result (None = unknown) and when.
    deploy_merge_sha = models.CharField(max_length=40, blank=True)
    deploy_revision_sha = models.CharField(max_length=40, blank=True)
    deploy_included = models.BooleanField(null=True, blank=True)
    deploy_compared_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    attempted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["tracking", "number"], name="improvement_pull_once")
        ]

    def __str__(self):
        return f"{self.tracking.repo}#{self.number}"


class SocialSettings(models.Model):
    """How Jeeves suggests social posts from the person's own website (ADR 0142): where the
    articles are listed, which Buffer channels a post goes to and when the next one is due.
    ``channels``: ``{network: {"id", "name"}}``, only the networks the person picked."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="social_settings"
    )
    enabled = models.BooleanField(_("Posts vorschlagen"), default=False)
    index_url = models.URLField(_("Artikelliste"), max_length=500, blank=True)
    channels = models.JSONField(_("Buffer-Kanäle"), default=dict, blank=True)
    next_on = models.DateField(_("Nächster Vorschlag"), null=True, blank=True)
    exhausted = models.BooleanField(_("Alle Artikel verwendet"), default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Einstellung Social-Posts")
        verbose_name_plural = _("Einstellungen Social-Posts")

    def __str__(self) -> str:
        return str(self.user)


class SocialPost(models.Model):
    """One suggested post about one article (ADR 0142). What became of it is the state
    of its proposal; ``settled`` says the next suggestion was scheduled from it. ``by_hand``: no
    suggestion, only the person's mark that they posted about this article themselves."""

    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    article_url = models.URLField(_("Artikel"), max_length=500)
    article_title = models.CharField(_("Titel"), max_length=300)
    images = models.JSONField(_("Bilder der Seite"), default=list, blank=True)
    task = models.ForeignKey(Task, null=True, on_delete=models.SET_NULL, related_name="+")
    proposal = models.ForeignKey(
        "jeeves_approvals.Proposal",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    settled = models.BooleanField(default=False)
    by_hand = models.BooleanField(_("Von Hand gepostet"), default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Social-Post")
        verbose_name_plural = _("Social-Posts")
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["on_behalf_of"],
                condition=models.Q(settled=False),
                name="social_one_open_post",
            )
        ]

    def __str__(self) -> str:
        return self.article_title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "social-post", str(self.pk))


class ChatConversation(models.Model):
    """A conversation in the chat (ADR 0146). Working memory only: never indexed, and deleted
    some days after its last message."""

    title = models.CharField(_("Titel"), max_length=200)
    # Text the person did not write was read here. Stays set: a later reply can repeat it.
    foreign = models.BooleanField(_("Fremder Text gelesen"), default=False)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        verbose_name = _("Chat-Gespräch")
        verbose_name_plural = _("Chat-Gespräche")
        ordering = ["-updated_at", "-pk"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "conversation", str(self.pk))

    @property
    def busy(self) -> bool:
        return self.messages.filter(status=ChatMessage.Status.WORKING).exists()


class ChatMessage(models.Model):
    """One message. A reply is created empty and filled by its task."""

    class Role(models.TextChoices):
        PERSON = "person", _("Du")
        JEEVES = "jeeves", _("Jeeves")

    class Status(models.TextChoices):
        WORKING = "working", _("Jeeves arbeitet")
        DONE = "done", _("Fertig")
        FAILED = "failed", _("Fehlgeschlagen")

    conversation = models.ForeignKey(
        ChatConversation, on_delete=models.CASCADE, related_name="messages"
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DONE)
    text = models.TextField(blank=True)
    # A reply's tool steps: ``{"tool", "argument", "result", "refs"}``, and the decided one.
    steps = models.JSONField(default=list, blank=True)
    pending = models.JSONField(default=dict, blank=True)
    # Answers code offers as buttons, e.g. a mail address; a click sends one as a message.
    choices = models.JSONField(default=list, blank=True)
    # Links under a reply, ``{"urn", "label", "path"}``; only things a tool returned.
    refs = models.JSONField(default=list, blank=True)
    error_type = models.CharField(max_length=100, blank=True)
    task_urn = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Chat-Nachricht")
        verbose_name_plural = _("Chat-Nachrichten")
        ordering = ["pk"]

    def __str__(self) -> str:
        return f"{self.role} #{self.pk}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "chatmessage", str(self.pk))


class ChatChange(models.Model):
    """One change the chat made, or one that waits for the person's click (ADR 0146).

    Only ``jeeves.orchestration.chat`` writes it. ``before`` is the todo as it was when the
    change was prepared; a waiting change is stale if what it touches looks different by then."""

    class Status(models.TextChoices):
        WAITING = "waiting", _("Wartet auf dich")
        DONE = "done", _("Ausgeführt")
        DISMISSED = "dismissed", _("Verworfen")
        STALE = "stale", _("Überholt")

    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name="changes")
    tool = models.CharField(max_length=30)
    arguments = models.JSONField(default=dict)
    before = models.JSONField(default=dict, blank=True)
    target_urn = models.CharField(max_length=200)
    label = models.CharField(max_length=200)
    path = models.CharField(max_length=300)
    status = models.CharField(max_length=10, choices=Status.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Änderung aus dem Chat")
        verbose_name_plural = _("Änderungen aus dem Chat")
        ordering = ["pk"]

    def __str__(self) -> str:
        return f"{self.tool} #{self.pk} {self.status}"
