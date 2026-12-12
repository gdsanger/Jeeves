"""Contexts and rules (ADR 0012, ADR 0013)."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from jsonschema import Draft202012Validator

CATEGORY_CHOICES = [("A", "A"), ("B", "B"), ("C", "C")]

CONDITION_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "field": {"type": "string", "pattern": r"^(input|result|context|status|confidence)"},
            "op": {"enum": ["eq", "ne", "in", "not_in", "contains", "lt", "gt", "exists"]},
            "value": {},
        },
        "required": ["field", "op"],
        "additionalProperties": False,
    },
}

EFFECT_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"enum": ["A", "B", "C"]},
        "targets": {"type": "object"},
        "contexts": {"type": "array", "items": {"type": "string"}},
    },
    "additionalProperties": False,
}


class Context(models.Model):
    """A sphere of life or business, used as a label; an object may carry several."""

    slug = models.SlugField(_("Kennung"), max_length=50, unique=True)
    name = models.CharField(_("Name"), max_length=100)
    description = models.TextField(_("Beschreibung"), blank=True)

    class Meta:
        verbose_name = _("Kontext")
        verbose_name_plural = _("Kontexte")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Rule(models.Model):
    """Data with a fixed schema; evaluated by ``jeeves.rules.engine``."""

    name = models.CharField(_("Name"), max_length=200)
    skill = models.CharField(
        _("Skill"), max_length=64, default="*", help_text=_("Skill-Name oder * für alle.")
    )
    priority = models.IntegerField(_("Priorität"), default=100)
    enabled = models.BooleanField(_("Aktiv"), default=True)
    conditions = models.JSONField(
        _("Bedingungen"), default=list, blank=True, help_text=_("Alle müssen zutreffen.")
    )
    effect = models.JSONField(_("Wirkung"), default=dict)
    note = models.TextField(_("Notiz"), blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Regel")
        verbose_name_plural = _("Regeln")
        ordering = ["priority", "id"]

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        self.clean()  # rules are data: never store one the engine cannot read
        super().save(*args, **kwargs)

    def clean(self) -> None:
        errors = {}
        for field, schema in (("conditions", CONDITION_SCHEMA), ("effect", EFFECT_SCHEMA)):
            problems = [
                e.message for e in Draft202012Validator(schema).iter_errors(getattr(self, field))
            ]
            if problems:
                errors[field] = problems
        if errors:
            raise ValidationError(errors)
