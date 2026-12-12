"""The single user Jeeves works for (ADR 0003)."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth import get_user_model


def principal():
    """Return the user on whose behalf autonomous runs act."""
    return get_user_model().objects.get(username=settings.JEEVES_PRINCIPAL_USERNAME)
