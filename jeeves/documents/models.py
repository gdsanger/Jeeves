"""Brands: the look of a context's documents (ADR 0089).

A brand is instance data, never repository content: the ISARtec brand exists only on the
ISARtec instance. Its label is a context label (``privat``, ``perculasoft``, ``gds``).
"""

from __future__ import annotations

from django.core.validators import RegexValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.storage.models import Upload

hex_color = RegexValidator(r"^#[0-9A-Fa-f]{6}$", _("Farbe als Hex-Wert, z. B. #1a2b3c."))
font_name = RegexValidator(
    r"^[A-Za-z0-9][A-Za-z0-9 \-]{0,59}$", _("Nur Buchstaben, Ziffern, Leerzeichen, Bindestrich.")
)
label_value = RegexValidator(
    r"^[a-z0-9][a-z0-9_\-]{0,39}$", _("Kleinbuchstaben, Ziffern, Bindestrich, Unterstrich.")
)


class Brand(models.Model):
    label = models.CharField(
        _("Kontext-Etikett"), max_length=40, unique=True, validators=[label_value]
    )
    name = models.CharField(_("Name"), max_length=100)
    primary_color = models.CharField(
        _("Primärfarbe"), max_length=7, default="#1E3A5F", validators=[hex_color]
    )
    secondary_color = models.CharField(
        _("Sekundärfarbe"), max_length=7, default="#4A5563", validators=[hex_color]
    )
    accent_color = models.CharField(
        _("Akzentfarbe"), max_length=7, default="#B5793C", validators=[hex_color]
    )
    text_color = models.CharField(
        _("Textfarbe"), max_length=7, default="#1F2328", validators=[hex_color]
    )
    light_color = models.CharField(
        _("Helle Fläche (Tabellen)"), max_length=7, default="#F2F4F7", validators=[hex_color]
    )
    heading_font = models.CharField(
        _("Schrift Überschriften"), max_length=60, default="Calibri", validators=[font_name]
    )
    body_font = models.CharField(
        _("Schrift Fließtext"), max_length=60, default="Calibri", validators=[font_name]
    )
    logo = models.ForeignKey(
        Upload,
        verbose_name=_("Logo"),
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    sender = models.TextField(_("Absender"), blank=True, max_length=600)
    footer = models.TextField(_("Fußzeile"), blank=True, max_length=600)
    signature = models.CharField(
        _("Name unter Briefen"),
        max_length=200,
        blank=True,
        help_text=_("Leer: die erste Zeile des Absenders."),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Erscheinungsbild")
        verbose_name_plural = _("Erscheinungsbilder")
        ordering = ["label"]

    def __str__(self) -> str:
        return self.name or self.label

    @classmethod
    def neutral(cls) -> Brand:
        """The built-in look when no context brand fits or the person picks none (never saved)."""
        return cls(
            label="",
            name="Jeeves",
            primary_color="#2F3E4E",
            secondary_color="#5B6773",
            accent_color="#3D7EA6",
            text_color="#1F2328",
            light_color="#F2F4F7",
            heading_font="Calibri",
            body_font="Calibri",
        )
