"""Connection health for the dashboard: derived from recent tool invocations, no probing."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from .models import Connection, ToolInvocation


def overview(hours: int = 24) -> list[dict]:
    """One entry per connection: ``off``, ``idle``, ``ok`` or ``warn`` (last call failed)."""
    since = timezone.now() - timedelta(hours=hours)
    entries = []
    for connection in Connection.objects.order_by("name"):
        if not connection.enabled:
            state = "off"
        else:
            last = (
                ToolInvocation.objects.filter(connection=connection, created_at__gte=since)
                .exclude(status=ToolInvocation.Status.REFUSED)
                .order_by("-created_at")
                .first()
            )
            state = "idle" if last is None else ("ok" if last.status == "ok" else "warn")
        entries.append({"name": connection.name, "slug": connection.slug, "state": state})
    return entries
