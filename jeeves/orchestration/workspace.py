"""The home page as a daily workspace (ADR 0122): what to decide first, what was done today.

Read only, by code, from local rows; no model and no remote call. ``decisions`` orders what
waits for the person so that the most urgent decision is one click away:

1. proposals whose approval ends today (or has ended), soonest first;
2. urgent failures: notices about Jeeves itself (health, backup) and Sentry errors;
3. the other open proposals, oldest first;
4. the other notices, oldest first.

The order is the same everywhere the list is shown; the page and its HTMX refresh read it from
here, never from a template's own sorting.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from jeeves.approvals.models import Proposal

from . import commitments, notices
from .models import Task, Todo

URGENT_SOURCES = (*notices.INTERNAL_SOURCES, "sentry")
SHOWN = 6


def _end_of_today() -> datetime:
    tomorrow = timezone.localdate() + timedelta(days=1)
    return timezone.make_aware(datetime.combine(tomorrow, time.min))


def _start_of_today() -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate(), time.min))


def decisions(user, limit: int = SHOWN) -> dict:
    """Open proposals and notices in the order the person should look at them."""
    end = _end_of_today()
    proposals = list(
        Proposal.objects.filter(on_behalf_of=user, status__in=Proposal.OPEN).order_by(
            "created_at", "pk"
        )
    )
    open_notices = list(notices.open_notices(user).order_by("first_seen_at", "pk"))
    items = []
    for p in proposals:
        expiring = p.expires_at is not None and p.expires_at < end
        items.append(
            {
                "kind": "proposal",
                "proposal": p,
                "rank": (0, p.expires_at) if expiring else (2, p.created_at),
                "expiring": expiring,
                "urgent": expiring,
                "title": p.title,
                "path": reverse("web:proposal", args=[p.pk]) + "?von=start",
            }
        )
    for n in open_notices:
        urgent = n.source in URGENT_SOURCES
        items.append(
            {
                "kind": "notice",
                "notice": n,
                "rank": (1 if urgent else 3, n.first_seen_at),
                "expiring": False,
                "urgent": urgent,
                "title": n.title,
                "path": n.url or reverse("web:inbox"),
            }
        )
    items.sort(key=lambda i: (i["rank"][0], i["rank"][1], i["title"]))
    return {
        "items": items[:limit],
        "first": items[0] if items else None,
        "count": len(items),
        "proposal_count": len(proposals),
        "notice_count": len(open_notices),
        "urgent": sum(i["urgent"] for i in items),
    }


def promises(user, limit: int = SHOWN) -> dict:
    """Open promises for the home page: overdue and due within a week first."""
    rows = commitments.upcoming(user, days=7)
    return {"rows": rows[:limit], "count": len(rows), "today": timezone.localdate()}


def completed(user, limit: int = 8) -> dict:
    """What got done today: todos the person closed, proposals decided, tasks Jeeves finished.

    A row disappears on the next refresh only when its source does (the day changes)."""
    start = _start_of_today()
    rows = []
    for todo in Todo.objects.filter(
        on_behalf_of=user, status=Todo.Status.DONE, closed_at__gte=start
    ).order_by("-closed_at")[:limit]:
        rows.append(
            {
                "at": todo.closed_at,
                "what": _("Aufgabe erledigt"),
                "title": todo.title,
                "path": reverse("web:todo", args=[todo.pk]),
            }
        )
    decided = Proposal.objects.filter(on_behalf_of=user, decided_at__gte=start).exclude(
        status__in=(*Proposal.OPEN, Proposal.Status.FOLDED)
    )
    for p in decided.order_by("-decided_at")[:limit]:
        rows.append(
            {
                "at": p.decided_at,
                "what": p.get_status_display(),
                "title": p.title,
                "path": reverse("web:proposal", args=[p.pk]),
            }
        )
    tasks_done = (
        Task.objects.filter(on_behalf_of=user, status=Task.Status.DONE, finished_at__gte=start)
        .exclude(kind=Task.Kind.CHAT)
        .count()
    )
    rows.sort(key=lambda r: r["at"], reverse=True)
    return {"rows": rows[:limit], "count": len(rows), "tasks_done": tasks_done}


def status(systems: dict, freshness_rows: list[dict]) -> dict:
    """The compact warning for the home page: the worst state, what is wrong in a few words and
    the sources that are not fresh. Details stay in the control room."""
    problems = []
    health = systems["health"]
    if health["stale"]:
        problems.append(_("Prüfungen laufen nicht (Worker?)"))
    problems += [f"{r.label}: {r.reason}" for r in health["problems"]]
    if systems["ai"] == "warn":
        problems.append(_("KI: letzter Aufruf fehlgeschlagen"))
    problems += [
        _("%(name)s: letzter Aufruf fehlgeschlagen") % {"name": c["name"]}
        for c in systems["connections"]
        if c["state"] == "warn"
    ]
    if systems["backup"]["state"] == "warn":
        problems.append(_("Datensicherung: nicht aktuell"))
    stale = [row for row in freshness_rows if row.get("warn")]
    if health["state"] == "error" or health["stale"]:
        state = "error"
    elif problems or stale:
        state = "warn"
    else:
        state = "ok"
    return {
        "state": state,
        "problems": problems,
        "freshness": stale,
        "sources": len(freshness_rows),
        "checked_at": health["checked_at"],
    }
