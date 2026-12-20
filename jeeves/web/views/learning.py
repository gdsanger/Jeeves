"""Rule suggestions learned from repeated decisions (ADR 0127). Everything goes through
``jeeves.orchestration.learned_rules``; a rule is written only by the accept click."""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.orchestration import learned_rules as service

PROBLEMS = {
    "status": gettext_lazy("Der Vorschlag ist nicht mehr offen."),
    "not_pilot": gettext_lazy("Dieser Skill ist nicht im Pilot."),
    "effect": gettext_lazy("Eine gelernte Regel setzt nur eine Kategorie, nie ein Ziel."),
    "skill": gettext_lazy("Eine gelernte Regel bleibt bei ihrem Skill."),
    "conditions": gettext_lazy("Eine gelernte Regel braucht eine Bedingung."),
    "invalid": gettext_lazy("Die Regel ist nicht gültig."),
    "json": gettext_lazy("Das ist kein gültiges JSON."),
    "preview": gettext_lazy("Erst die Vorschau für genau diesen Kandidaten berechnen."),
    "conflicts": gettext_lazy(
        "Die Vorschau zeigt Fälle, die du geändert oder abgelehnt hast. Sieh dir die Ausnahmen "
        "an und bestätige sie beim Übernehmen, oder engere den Kandidaten ein."
    ),
    "pattern": gettext_lazy("Das Muster trägt nicht mehr (zu wenige oder uneinige Fälle)."),
    "days": gettext_lazy("Bitte einen Zeitraum wählen."),
    "bounds": gettext_lazy(
        "Zeitraum 14 bis 365 Tage, mindestens 5 bis 100 Entscheidungen, 75 bis 100 % gleich."
    ),
}


def _row(request, pk: int):
    row = service.get(pk, request.user)
    if row is None:
        raise Http404
    return row


@login_required
def suggestions_page(request):
    return render(
        request,
        "web/learned_suggestions.html",
        {
            "nav": "control",
            "rows": service.listing(request.user)[:100],
            "regressions": {r.pk for r in service.regressions(request.user)},
            "limits": service.thresholds(request.user),
            "defaults": service.default_thresholds(),
            "bounds": service.BOUNDS,
            "pilots": service.PILOTS,
        },
    )


@login_required
@require_POST
def suggestions_detect(request):
    count = service.detect(request.user)
    messages.success(request, _("Geprüft. Offene Vorschläge: %(n)s") % {"n": count})
    return redirect("web:learned_suggestions")


@login_required
@require_POST
def suggestions_settings(request):
    try:
        values = {
            name: int(request.POST.get(name, ""))
            for name in ("window_days", "min_decisions", "min_agreement")
        }
        if request.POST.get("reset") == "1":
            defaults = service.default_thresholds()
            values = {
                "window_days": defaults.window_days,
                "min_decisions": defaults.min_decisions,
                "min_agreement": defaults.min_agreement,
            }
        service.configure(request.user, **values, by_user=request.user)
        messages.success(request, _("Gespeichert. Die nächste Suche nach Mustern nutzt sie."))
    except ValueError:
        messages.error(request, PROBLEMS["bounds"])
    except service.LearningError as exc:
        messages.error(request, PROBLEMS.get(exc.reason, _("Das ging nicht.")))
    return redirect("web:learned_suggestions")


@login_required
def suggestion_detail(request, pk: int):
    row = _row(request, pk)
    current = service.preview_is_current(row)
    problems = service.constraints(row) if row.status == "open" else []
    return render(
        request,
        "web/learned_suggestion.html",
        {
            "nav": "control",
            "row": row,
            "candidate": json.dumps(row.candidate, indent=2, ensure_ascii=False),
            "preview_current": current,
            "simulation": row.simulation.result if row.simulation and current else None,
            "problems": [PROBLEMS.get(p, p) for p in problems],
            "blocking": [p for p in problems if p != "conflicts"],
            "monitor": service.monitor(row),
            "mute_days": service.MUTE_DAYS,
        },
    )


@login_required
@require_POST
def suggestion_action(request, pk: int, action: str):
    row = _row(request, pk)
    try:
        days = int(request.POST.get("days") or 90)
    except ValueError:
        days = 0
    try:
        if action == "bearbeiten":
            service.edit(row, request.POST.get("candidate", ""), by_user=request.user)
        elif action == "vorschau":
            service.preview(row, by_user=request.user)
        elif action == "uebernehmen":
            service.accept(
                row,
                by_user=request.user,
                conflicts_seen=request.POST.get("conflicts_seen") == "on",
            )
            messages.success(request, _("Regel übernommen. Sie gilt für neue Läufe."))
        elif action == "ablehnen":
            service.decline(row, days=days, by_user=request.user)
        elif action == "stumm":
            service.mute(row, days=days, by_user=request.user)
        elif action == "zuruecknehmen":
            service.revert(row, by_user=request.user)
            messages.success(request, _("Zurückgenommen. Neue Läufe gehen wieder wie vorher."))
        else:
            raise Http404
    except service.LearningError as exc:
        messages.error(request, PROBLEMS.get(exc.reason, _("Das ging nicht.")))
    return redirect("web:learned_suggestion", pk=row.pk)
