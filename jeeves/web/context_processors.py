"""Template context available on every page."""

from __future__ import annotations

from jeeves.orchestration import health
from jeeves.orchestration.models import Autonomy


def autonomy(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {}
    return {"autonomy_paused": Autonomy.current().paused, "health_state": health.state()}
