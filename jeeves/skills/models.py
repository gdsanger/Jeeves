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
