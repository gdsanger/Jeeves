"""Memory: confirmed facts and condensed experience (ADR 0030)."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from pgvector.django import VectorField

from jeeves.core.urn import URN

# BGE-M3, like the context index. Memory may not import jeeves.context (same layer).
EMBEDDING_DIMENSIONS = 1024


class Fact(models.Model):
    """A durable fact about the principal or their world. Only confirmed facts are used."""

    class Status(models.TextChoices):
        PROPOSED = "proposed", _("Vorgeschlagen")
        CONFIRMED = "confirmed", _("Bestätigt")
        REJECTED = "rejected", _("Verworfen")
        RETIRED = "retired", _("Nicht mehr gültig")

    class Origin(models.TextChoices):
        USER = "user", _("Von Hand")
        SKILL = "skill", _("Vorschlag aus einem Lauf")

    text = models.CharField(_("Fakt"), max_length=500)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    status = models.CharField(
        _("Status"), max_length=10, choices=Status.choices, default=Status.PROPOSED
    )
    origin = models.CharField(_("Herkunft"), max_length=10, choices=Origin.choices)
    run_urn = models.CharField(_("Lauf"), max_length=200, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    # A richer proposal for a confirmed fact: confirming it retires the older one (ADR 0050).
    supersedes = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="superseded_by",
        verbose_name=_("Ersetzt"),
    )
    # Only used to find similar facts; never shown, never part of a prompt.
    embedding = VectorField(dimensions=EMBEDDING_DIMENSIONS, null=True, blank=True)
    embedding_model = models.CharField(max_length=100, blank=True)

    class Meta:
        verbose_name = _("Fakt")
        verbose_name_plural = _("Fakten")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.text[:80]

    @property
    def urn(self) -> URN:
        return URN("jeeves", "fact", str(self.pk))


class Experience(models.Model):
    """What happened to a skill's or agent's work, condensed from the audit log by code."""

    skill = models.CharField(_("Skill/Agent"), max_length=64, unique=True)
    summary = models.TextField(_("Zusammenfassung"))
    stats = models.JSONField(default=dict)
    window_days = models.PositiveIntegerField(default=90)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Erfahrung")
        verbose_name_plural = _("Erfahrungen")
        ordering = ["skill"]

    def __str__(self) -> str:
        return self.skill
