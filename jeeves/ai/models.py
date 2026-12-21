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
    # Berlin month / day the cost belongs to (ADR 0114). A call that settles after midnight still
    # belongs to the period it started in. Null on rows from before ADR 0114: those count by
    # ``created_at``.
    estimate_eur = models.DecimalField(
        _("Schätzung (EUR)"), max_digits=12, decimal_places=6, null=True, blank=True
    )
    period_month = models.DateField(_("Monat"), null=True, blank=True, db_index=True)
    period_day = models.DateField(_("Tag"), null=True, blank=True, db_index=True)
    reservation = models.ForeignKey(
        "BudgetReservation",
        verbose_name=_("Reservierung"),
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="calls",
    )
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
    # The provider's own explanation of a refused call (``ProviderError.detail``), never content
    # of our request; shown in the control room so a refusal can be understood.
    error_detail = models.CharField(_("Fehlermeldung des Anbieters"), max_length=500, blank=True)

    class Meta:
        verbose_name = _("KI-Aufruf")
        verbose_name_plural = _("KI-Aufrufe")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model} {self.status}"


class BudgetReservation(models.Model):
    """The money a call may spend, held from before the provider is reached until it is settled
    (ADR 0114). One row per call, in strict budget mode only. Metadata only: no prompts.

    ``active`` and ``uncertain`` rows count against every limit at ``reserved_eur``, the
    conservative upper bound. ``settled`` rows have booked their real cost as ``AiCall`` rows.
    ``released`` means the provider was provably never reached. ``uncertain`` (timeout, ambiguous
    failure, crashed worker) stays counted until an operator reconciles it.
    """

    class State(models.TextChoices):
        ACTIVE = "active", _("Reserviert")
        SETTLED = "settled", _("Abgerechnet")
        RELEASED = "released", _("Freigegeben")
        UNCERTAIN = "uncertain", _("Ungewiss")
        RECONCILED = "reconciled", _("Abgeglichen")

    class Priority(models.TextChoices):
        INTERACTIVE = "interactive", _("Interaktiv")
        BACKGROUND = "background", _("Hintergrund")

    created_at = models.DateTimeField(_("Zeitpunkt"), auto_now_add=True, db_index=True)
    settled_at = models.DateTimeField(_("Abgerechnet am"), null=True, blank=True)
    state = models.CharField(
        _("Zustand"), max_length=12, choices=State.choices, default=State.ACTIVE, db_index=True
    )
    priority = models.CharField(
        _("Klasse"), max_length=12, choices=Priority.choices, default=Priority.INTERACTIVE
    )
    # Berlin month (first day) and day at the start. The reservation, and every call booked
    # for it, belong to these periods whenever they settle.
    period_month = models.DateField(_("Monat"), db_index=True)
    period_day = models.DateField(_("Tag"))
    kind = models.CharField(_("Art"), max_length=12, choices=AiCall.Kind.choices)
    provider = models.CharField(_("Anbieter"), max_length=40)
    model = models.CharField(_("Modell"), max_length=100)
    skill = models.CharField(_("Skill"), max_length=100, blank=True)
    run_urn = models.CharField(_("Lauf"), max_length=200, blank=True, db_index=True)
    job_urn = models.CharField(_("Auftrag"), max_length=200, blank=True, db_index=True)
    reserved_eur = models.DecimalField(_("Reserviert (EUR)"), max_digits=12, decimal_places=6)
    estimate_eur = models.DecimalField(
        _("Schätzung (EUR)"), max_digits=12, decimal_places=6, default=0
    )
    actual_eur = models.DecimalField(
        _("Tatsächlich (EUR)"), max_digits=12, decimal_places=6, null=True, blank=True
    )
    error_type = models.CharField(_("Fehlerart"), max_length=100, blank=True)

    class Meta:
        verbose_name = _("Budget-Reservierung")
        verbose_name_plural = _("Budget-Reservierungen")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model} {self.state} {self.reserved_eur}"


class BudgetAlert(models.Model):
    """One persisted alert per month and threshold (75, 90, 100 percent), ADR 0114."""

    month = models.DateField(_("Monat"))
    threshold = models.PositiveSmallIntegerField(_("Schwelle (%)"))
    spent_eur = models.DecimalField(_("Verbraucht (EUR)"), max_digits=12, decimal_places=6)
    budget_eur = models.DecimalField(_("Budget (EUR)"), max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(_("Zeitpunkt"), auto_now_add=True)

    class Meta:
        verbose_name = _("Budget-Warnung")
        verbose_name_plural = _("Budget-Warnungen")
        ordering = ["-month", "-threshold"]
        constraints = [
            models.UniqueConstraint(fields=["month", "threshold"], name="ai_alert_once_per_month")
        ]

    def __str__(self) -> str:
        return f"{self.month:%Y-%m} {self.threshold}%"
