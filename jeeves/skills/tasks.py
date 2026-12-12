"""Background entry points for django-q (ADR 0002)."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.utils import timezone
from django_q.exceptions import TimeoutException

from .models import SkillRun
from .runner import run_skill


def run_skill_task(name: str, inputs: dict, user_id: int, source_urn: str = "") -> int:
    user = get_user_model().objects.get(pk=user_id)
    try:
        return run_skill(name, inputs, on_behalf_of=user, source_urn=source_urn).pk
    except TimeoutException:
        # Escapes ``except Exception`` (SystemExit subclass). Leave a terminal state.
        SkillRun.objects.filter(
            skill=name, source_urn=source_urn, status=SkillRun.Status.RUNNING
        ).update(status=SkillRun.Status.ERROR, error_type="timeout", finished_at=timezone.now())
        raise
