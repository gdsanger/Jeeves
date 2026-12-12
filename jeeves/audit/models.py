"""Append-only audit log.

The application refuses updates and deletes (model and queryset), and a
database trigger enforces the same, so not even raw SQL can rewrite history.
Entries never contain content (mail bodies, prompts, results), only metadata.
"""

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class AuditLogIsAppendOnly(Exception):
    """Raised on any attempt to change or remove an audit entry."""


class AuditEntryQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise AuditLogIsAppendOnly("audit entries cannot be updated")

    def delete(self):
        raise AuditLogIsAppendOnly("audit entries cannot be deleted")


class AuditEntry(models.Model):
    class ActorType(models.TextChoices):
        USER = "user", _("Benutzer")
        JEEVES = "jeeves", _("Jeeves")

    class Outcome(models.TextChoices):
        OK = "ok", _("Erfolgreich")
        UNCLEAR = "unclear", _("Unklar")
        FAILED = "failed", _("Fehlgeschlagen")

    created_at = models.DateTimeField(_("Zeitpunkt"), auto_now_add=True, db_index=True)
    actor_type = models.CharField(_("Akteur"), max_length=16, choices=ActorType.choices)
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_("Benutzer"),
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_("Im Auftrag von"),
        on_delete=models.PROTECT,
        related_name="+",
    )
    action = models.CharField(_("Aktion"), max_length=200)
    object_urn = models.CharField(_("Objekt"), max_length=500, blank=True, db_index=True)
    skill = models.CharField(_("Skill/Agent und Version"), max_length=200, blank=True)
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    outcome = models.CharField(_("Ergebnis"), max_length=16, choices=Outcome.choices)
    cost_eur = models.DecimalField(_("Kosten (EUR)"), max_digits=10, decimal_places=4, null=True)
    approval_urn = models.CharField(_("Freigabe"), max_length=200, blank=True)
    details = models.JSONField(_("Details (nur Metadaten)"), default=dict, blank=True)

    objects = AuditEntryQuerySet.as_manager()

    class Meta:
        verbose_name = _("Protokolleintrag")
        verbose_name_plural = _("Protokoll")
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.object_urn}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AuditLogIsAppendOnly("audit entries cannot be updated")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditLogIsAppendOnly("audit entries cannot be deleted")

    @property
    def actor_label(self) -> str:
        """Human readable actor, e.g. 'Jeeves im Auftrag von Christian'."""
        principal = self.on_behalf_of.get_short_name() or self.on_behalf_of.get_username()
        if self.actor_type == self.ActorType.JEEVES:
            return _("Jeeves im Auftrag von %(name)s") % {"name": principal}
        return principal
