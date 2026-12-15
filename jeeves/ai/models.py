"""Price table and call ledger of the AI gateway (ADR 0016)."""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.utils.translation import gettext_lazy as _

MTOK = Decimal(1_000_000)


class ModelPrice(models.Model):
    """Our own price list. Costs are never taken from a provider response."""

    class Currency(models.TextChoices):
        USD = "USD", "USD"
        EUR = "EUR", "EUR"

    provider = models.CharField(_("Anbieter"), max_length=40)
    model = models.CharField(_("Modell"), max_length=100)
    valid_from = models.DateField(_("Gültig ab"))
    currency = models.CharField(_("Währung"), max_length=3, choices=Currency.choices)
    input_per_mtok = models.DecimalField(
        _("Eingabe je 1 Mio. Tokens"), max_digits=10, decimal_places=4
    )
    output_per_mtok = models.DecimalField(
        _("Ausgabe je 1 Mio. Tokens"), max_digits=10, decimal_places=4, default=0
    )
    cache_read_per_mtok = models.DecimalField(
        _("Cache-Lesen je 1 Mio. Tokens"), max_digits=10, decimal_places=4, default=0
    )
    cache_write_per_mtok = models.DecimalField(
        _("Cache-Schreiben je 1 Mio. Tokens"), max_digits=10, decimal_places=4, default=0
    )
    # A service billed per request instead of per token, e.g. a web search (ADR 0087).
    per_request = models.DecimalField(
        _("Preis je Aufruf"), max_digits=10, decimal_places=6, default=0
    )
    note = models.CharField(_("Notiz"), max_length=200, blank=True)

    class Meta:
        verbose_name = _("Modellpreis")
        verbose_name_plural = _("Modellpreise")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "model", "valid_from"], name="ai_price_unique_per_day"
            )
        ]
        ordering = ["provider", "model", "-valid_from"]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model} ab {self.valid_from}"

    def cost(self, *, input_tokens=0, output_tokens=0, cache_read=0, cache_write=0) -> Decimal:
        """Cost in this price's currency."""
        return (
            Decimal(input_tokens) * self.input_per_mtok
            + Decimal(output_tokens) * self.output_per_mtok
            + Decimal(cache_read) * self.cache_read_per_mtok
            + Decimal(cache_write) * self.cache_write_per_mtok
        ) / MTOK


class AiCall(models.Model):
    """One booked model call. Metadata only: no prompts, no outputs."""

    class Kind(models.TextChoices):
        COMPLETE = "complete", _("Text")
        STRUCTURED = "structured", _("Strukturiert")
        EMBED = "embed", _("Embedding")
        # A whole Agent SDK session (code research, ADR 0057), booked once at its end.
        AGENT = "agent", _("Agenten-Sitzung")
        # A paid service call that is not a model, e.g. a web search (ADR 0087).
        SERVICE = "service", _("Dienst-Aufruf")

    class Status(models.TextChoices):
        OK = "ok", _("Erfolgreich")
        REFUSED = "refused", _("Vom Modell abgelehnt")
        ERROR = "error", _("Fehler")
        BUDGET_EXCEEDED = "budget_exceeded", _("Budget erschöpft")
        NO_PRICE = "no_price", _("Kein Preis hinterlegt")

    created_at = models.DateTimeField(_("Zeitpunkt"), auto_now_add=True, db_index=True)
    provider = models.CharField(_("Anbieter"), max_length=40)
    model = models.CharField(_("Modell"), max_length=100)
    requested_model = models.CharField(_("Angefragtes Modell"), max_length=100)
    kind = models.CharField(_("Art"), max_length=12, choices=Kind.choices)
    status = models.CharField(_("Status"), max_length=16, choices=Status.choices)
    skill = models.CharField(_("Skill"), max_length=100, blank=True)
    run_urn = models.CharField(_("Lauf"), max_length=200, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cache_write_tokens = models.PositiveIntegerField(default=0)
    cost_eur = models.DecimalField(_("Kosten (EUR)"), max_digits=12, decimal_places=6, default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    error_type = models.CharField(_("Fehlerart"), max_length=100, blank=True)

    class Meta:
        verbose_name = _("KI-Aufruf")
        verbose_name_plural = _("KI-Aufrufe")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model} {self.status}"
