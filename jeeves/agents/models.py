"""Agent runs."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from jeeves.core.urn import URN


class AgentRun(models.Model):
    """One run of an agent. Steps are executed one job at a time (ADR 0025).

    ``phase`` says what the next job does: ``decide`` asks the model for the next step,
    ``skill`` runs the pending step's skill, ``done`` means finished. ``steps`` holds one
    entry per step with its state ``pending``, ``running`` or ``done``.
    """

    class Status(models.TextChoices):
        RUNNING = "running", _("Läuft")
        OK = "ok", _("Erfolgreich")
        UNCLEAR = "unclear", _("Unklar")
        ERROR = "error", _("Fehler")

    class Outcome(models.TextChoices):
        """How a case ended (ADR 0101); empty for agents without a case file."""

        NONE = "", _("–")
        SOLVED = "solved", _("Gelöst")
        PARTIAL = "partial", _("Teilweise gelöst")
        GAVE_UP = "gave_up", _("Aufgegeben")

    class Phase(models.TextChoices):
        DECIDE = "decide", _("Entscheidet")
        SKILL = "skill", _("Führt Skill aus")
        DONE = "done", _("Fertig")

    agent = models.CharField(_("Agent"), max_length=64)
    agent_version = models.CharField(max_length=16, blank=True)
    status = models.CharField(_("Status"), max_length=10, choices=Status.choices)
    phase = models.CharField(_("Phase"), max_length=10, choices=Phase.choices)
    error_type = models.CharField(max_length=100, blank=True)
    inputs = models.JSONField(_("Eingaben"), default=dict)
    steps = models.JSONField(_("Schritte"), default=list)
    summary = models.TextField(_("Zusammenfassung"), blank=True)
    # Case file (ADR 0101): the hypotheses with their history, and how the case ended. What
    # each step brought (``finding``, ``useful``) is kept on the step itself.
    hypotheses = models.JSONField(_("Hypothesen"), default=list, blank=True)
    outcome = models.CharField(
        _("Ausgang"), max_length=10, choices=Outcome.choices, blank=True, default=""
    )
    contexts = models.JSONField(_("Kontexte"), default=list, blank=True)
    has_written = models.BooleanField(_("Hat geschrieben"), default=False)
    proposal_urn = models.CharField(max_length=200, blank=True)
    task_urn = models.CharField(_("Auftrag"), max_length=200, db_index=True)
    cost_eur = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    on_behalf_of = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Agenten-Lauf")
        verbose_name_plural = _("Agenten-Läufe")
        ordering = ["-started_at"]

    def __str__(self) -> str:
        return f"{self.agent} #{self.pk} {self.status}"

    @property
    def urn(self) -> URN:
        return URN("jeeves", "agentrun", str(self.pk))

    def step_urn(self, index: int) -> URN:
        return URN("jeeves", "agentstep", f"{self.pk}-{index}")

    def step_proposals(self):
        """Proposals made by the skill runs of this agent's steps."""
        from jeeves.approvals.models import Proposal
        from jeeves.skills.models import SkillRun

        runs = SkillRun.objects.filter(source_urn__startswith=f"jeeves:agentstep:{self.pk}-")
        return Proposal.objects.filter(run_urn__in=[str(r.urn) for r in runs.only("pk")])
