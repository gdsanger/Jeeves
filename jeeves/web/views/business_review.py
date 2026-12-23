"""The weekly business review (ADR 0126): generate, read, mark reviewed, configure.
Everything goes through ``jeeves.orchestration.weekly_review``."""

from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.orchestration import weekly_review as service

WEEKDAYS = [
    (0, gettext_lazy("Montag")),
    (1, gettext_lazy("Dienstag")),
    (2, gettext_lazy("Mittwoch")),
    (3, gettext_lazy("Donnerstag")),
    (4, gettext_lazy("Freitag")),
    (5, gettext_lazy("Samstag")),
    (6, gettext_lazy("Sonntag")),
]
LABELS = {
    "approvals_open": gettext_lazy("Offene Freigaben am Wochenende"),
    "approvals_median_hours": gettext_lazy("Wartezeit bis Entscheidung (Median, Std.)"),
    "invoices_overdue": gettext_lazy("Überfällige Rechnungen"),
    "support_open": gettext_lazy("Offene Support-Fälle"),
    "errors_carried": gettext_lazy("Wiederkehrende Fehler"),
    "commitments_open": gettext_lazy("Offene Zusagen"),
    "commitments_overdue": gettext_lazy("Davon überfällig"),
    "website_visitors": gettext_lazy("Besucher der Homepage"),
}


@login_required
def reviews_page(request):
    user = request.user
    settings = service.settings_of(user)
    return render(
        request,
        "web/weekly_reviews.html",
        {
            "nav": "weekly_review",
            "reports": service.reports(user)[:26],
            "last_week": service.last_complete_week(user),
            "settings": settings,
            "weekdays": WEEKDAYS,
            "can_schedule": service.can_schedule(user),
            "reviewed": service.reviewed_count(user),
            "needed": service.REVIEWS_BEFORE_SCHEDULE,
        },
    )


@login_required
@require_POST
def review_generate(request):
    user = request.user
    week = service.last_complete_week(user)
    raw = request.POST.get("day") or ""
    if raw:
        try:
            week = service.week_of(user, date.fromisoformat(raw))
        except ValueError:
            messages.error(request, _("Bitte ein gültiges Datum wählen."))
            return redirect("web:weekly_reviews")
    try:
        report = service.generate(user, week, by_user=user)
    except service.ReviewError:
        messages.error(request, _("Diese Woche ist noch nicht zu Ende."))
        return redirect("web:weekly_reviews")
    return redirect("web:weekly_review", pk=report.pk)


@login_required
@require_POST
def review_settings(request):
    try:
        service.configure(
            request.user,
            week_starts_on=int(request.POST.get("week_starts_on") or 0),
            scheduled=request.POST.get("scheduled") == "on",
            by_user=request.user,
        )
    except (ValueError, service.ReviewError):
        messages.error(
            request, _("Automatisch geht erst, wenn du zwei Berichte durchgesehen hast.")
        )
    else:
        messages.success(request, _("Gespeichert."))
    return redirect("web:weekly_reviews")


def _report(request, pk: int):
    report = service.reports(request.user).filter(pk=pk).first()
    if report is None:
        raise Http404
    return report


@login_required
def review_detail(request, pk: int):
    report = _report(request, pk)
    rows = [
        {**row, "label": LABELS.get(row["key"], row["key"])} for row in service.comparison(report)
    ]
    return render(
        request,
        "web/weekly_review.html",
        {"nav": "weekly_review", "report": report, "f": report.figures, "comparison": rows},
    )


@login_required
@require_POST
def review_mark(request, pk: int):
    service.mark_reviewed(_report(request, pk), by_user=request.user)
    return redirect("web:weekly_review", pk=pk)
