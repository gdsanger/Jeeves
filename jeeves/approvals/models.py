"""Proposals and their action executions."""

from __future__ import annotations

import hashlib
import json

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.core.urn import URN


def fingerprint(category: str, actions: list[dict]) -> str:
    """Hash over everything that would be executed. Any change makes an approval stale."""
    canonical = json.dumps(
        {"category": category, "actions": actions},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class Proposal(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", _("Wartet auf Freigabe")
        UNCLEAR = "unclear", _("Unklar, bitte prüfen")
        APPROVED = "approved", _("Freigegeben")
        REJECTED = "rejected", _("Abgelehnt")
        EXPIRED = "expired", _("Abgelaufen")
        EXECUTED = "executed", _("Ausgeführt")
        FAILED = "failed", _("Fehlgeschlagen")
        DISMISSED = "dismissed", _("Erledigt")
        FOLDED = "folded", _("Zusammengeführt")

    OPEN = (Status.PENDING, Status.UNCLEAR)

    skill = models.CharField(_("Skill"), max_length=64)
    run_urn = models.CharField(_("Lauf"), max_length=200)
    category = models.CharField(_("Kategorie"), max_length=1)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    title = models.CharField(_("Titel"), max_length=300)
    summary = models.TextField(_("Begründung"), blank=True)
    actions = models.JSONField(_("Aktionen"), default=list)
    fingerprint = models.CharField(max_length=64)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(_("Läuft ab"), null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    decision_note = models.TextField(_("Notiz zur Entscheidung"), blank=True)
    retry_of = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="retried_by",
        verbose_name=_("Erneut vorgeschlagen aus"),
        help_text=_("Ein abgewiesener Vorschlag, der hiermit erneut zur Freigabe kommt."),
    )

    class Meta:
        verbose_name = _("Vorschlag")
        verbose_name_plural = _("Vorschläge")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.title

    @property
    def urn(self) -> URN:
        return URN("jeeves", "proposal", str(self.pk))


class ActionExecution(models.Model):
    """One executed action. The unique constraint is the at-most-once guarantee."""

    class Status(models.TextChoices):
        RUNNING = "running", _("Läuft")
        OK = "ok", _("Erfolgreich")
        ERROR = "error", _("Fehler")
        REFUSED = "refused", _("Abgewiesen")
        SKIPPED = "skipped", _("Übersprungen")

    proposal = models.ForeignKey(Proposal, on_delete=models.PROTECT, related_name="executions")
    index = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=100)
    status = models.CharField(max_length=10, choices=Status.choices)
    error_type = models.CharField(max_length=100, blank=True)
    output = models.JSONField(
        default=dict,
        blank=True,
        help_text="Structured tool output (ids), for later actions of the same proposal.",
    )
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Aktionsausführung")
        verbose_name_plural = _("Aktionsausführungen")
        ordering = ["proposal", "index"]
        constraints = [
            models.UniqueConstraint(fields=["proposal", "index"], name="action_once_per_proposal")
        ]

    def __str__(self) -> str:
        return f"{self.name} {self.status}"

    # An action that started may have changed something, even if it then failed.
    MAY_HAVE_WRITTEN = (Status.RUNNING, Status.OK, Status.ERROR)

    @classmethod
    def wrote(cls, proposal_ids) -> bool:
        """Whether any action of these proposals may have written (used by recovery)."""
        return cls.objects.filter(
            proposal_id__in=list(proposal_ids), status__in=cls.MAY_HAVE_WRITTEN
        ).exists()
