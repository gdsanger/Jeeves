"""Skill runs."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.core.urn import URN


class SkillRun(models.Model):
    class Status(models.TextChoices):
        RUNNING = "running", _("Läuft")
        OK = "ok", _("Erfolgreich")
        UNCLEAR = "unclear", _("Unklar")
        ERROR = "error", _("Fehler")

    skill = models.CharField(_("Skill"), max_length=64)
    skill_version = models.CharField(max_length=16, blank=True)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    error_type = models.CharField(max_length=100, blank=True)
    inputs = models.JSONField(_("Eingaben"), default=dict)
    result = models.JSONField(_("Ergebnis"), null=True, blank=True)
    confidence = models.FloatField(_("Sicherheit"), null=True, blank=True)
    reasoning = models.TextField(_("Begründung"), blank=True)
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    category = models.CharField(_("Kategorie"), max_length=1, blank=True)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    rule_ids = models.JSONField(default=list, blank=True)
    proposal_urn = models.CharField(max_length=200, blank=True)
    source_urn = models.CharField(_("Auslöser"), max_length=200, blank=True)
    task_urn = models.CharField(_("Auftrag"), max_length=200, db_index=True)
    cost_eur = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Skill-Lauf")
        verbose_name_plural = _("Skill-Läufe")
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"{self.skill} #{self.pk} {self.status}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "run", str(self.pk))


class SkillDraft(models.Model):
    """A skill written by AI through the Jeeves MCP server. It takes effect only after a person
    accepts it in the app (ADR 0033)."""

    class Status(models.TextChoices):
        DRAFT = "draft", _("Entwurf")
        ACCEPTED = "accepted", _("Übernommen")
        DISCARDED = "discarded", _("Verworfen")

    name = models.CharField(_("Skill"), max_length=64)
    skill_md = models.TextField()
    jeeves_yaml = models.TextField()
    problems = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    note = models.CharField(_("Notiz"), max_length=500, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        verbose_name = _("Skill-Entwurf")
        verbose_name_plural = _("Skill-Entwürfe")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name} ({self.status})"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "skilldraft", str(self.pk))


class WebSource(models.Model):
    """A URL a web research came across (ADR 0087), per task.

    The ledger is also the allow-list of ``fetch_page``: a page is read only if it is here for
    the same task, found by a search of that task or given by the person. A URL the research
    model writes is not fetched unless it is one of these. Metadata only: no page text.
    """

    class Origin(models.TextChoices):
        SEARCH = "search", _("Suchtreffer")
        PERSON = "person", _("Von Christian")

    class Status(models.TextChoices):
        FOUND = "found", _("Gefunden")
        READ = "read", _("Gelesen")
        REFUSED = "refused", _("Nicht gelesen")

    task_urn = models.CharField(_("Auftrag"), max_length=200, db_index=True)
    url = models.CharField(_("Adresse"), max_length=2000)
    title = models.CharField(_("Titel"), max_length=300, blank=True)
    snippet = models.CharField(_("Auszug"), max_length=600, blank=True)
    origin = models.CharField(_("Herkunft"), max_length=10, choices=Origin.choices)
    query = models.CharField(_("Suchanfrage"), max_length=400, blank=True)
    round = models.PositiveSmallIntegerField(_("Runde"), default=0)
    rank = models.PositiveSmallIntegerField(_("Rang"), default=0)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.FOUND
    )
    # Why a page was not read, as a code (``robots``, ``timeout`` …), never page text.
    error_type = models.CharField(max_length=50, blank=True)
    read_round = models.PositiveSmallIntegerField(null=True, blank=True)
    # Where the page ended up after redirects (ADR 0111): two hits that lead to the same page
    # are read once.
    final_url = models.CharField(max_length=2000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Webquelle")
        verbose_name_plural = _("Webquellen")
        ordering = ["task_urn", "round", "rank", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["task_urn", "url"], name="websource_unique_per_task")
        ]

    def __str__(self) -> str:
        return self.url


class WebQuery(models.Model):
    """A search query a web research sent (ADR 0087), shown with the report so the person sees
    what left Jeeves. Query text and number of hits only."""

    task_urn = models.CharField(_("Auftrag"), max_length=200, db_index=True)
    round = models.PositiveSmallIntegerField(_("Runde"))
    query = models.CharField(_("Suchanfrage"), max_length=400)
    hits = models.PositiveSmallIntegerField(_("Treffer"), default=0)
    error_type = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Suchanfrage")
        verbose_name_plural = _("Suchanfragen")
        ordering = ["task_urn", "round", "pk"]

    def __str__(self) -> str:
        return self.query
