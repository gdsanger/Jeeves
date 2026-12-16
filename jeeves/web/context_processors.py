"""Template context available on every page."""

from __future__ import annotations

from jeeves.orchestration import health
from jeeves.orchestration.models import Autonomy


def autonomy(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    return {
        "autonomy_paused": Autonomy.current().paused,
        "health_state": health.state(),
        "user_initials": initials(request.user),
    }


def initials(user) -> str:
    """Up to two letters for the profile button: first and last name, else the user name."""
    parts = [user.first_name.strip(), user.last_name.strip()]
    letters = "".join(part[0] for part in parts if part)
    return (letters or user.get_username()[:2]).upper()
