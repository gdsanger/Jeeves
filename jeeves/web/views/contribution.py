"""The contribution report in the control room (ADR 0117). Reads only through
``jeeves.orchestration.contribution``; the one write is the person's own time baseline."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.orchestration import contribution


class BaselineForm(forms.Form):
    skill = forms.CharField(max_length=64)
    manual_minutes = forms.IntegerField(
        label=gettext_lazy("Von Hand (Minuten)"), min_value=0, max_value=24 * 60
    )
    review_minutes = forms.IntegerField(
        label=gettext_lazy("Prüfen (Minuten)"), min_value=0, max_value=24 * 60, required=False
    )


def _days(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return contribution.DEFAULT_WINDOW


@login_required
def contribution_report(request):
    report = contribution.report(request.user, _days(request.GET.get("tage")))
    return render(request, "web/contribution.html", {"nav": "control", "report": report})


@login_required
@require_POST
def contribution_baseline(request):
    form = BaselineForm(request.POST)
    days = _days(request.POST.get("tage"))
    if form.is_valid():
        data = form.cleaned_data
        try:
            contribution.set_baseline(
                request.user,
                data["skill"],
                data["manual_minutes"],
                data["review_minutes"] or 0,
            )
        except contribution.BaselineError:
            messages.error(request, _("Die Zeitannahme ist ungültig."))
        else:
            messages.success(request, _("Zeitannahme gespeichert."))
    else:
        messages.error(request, _("Die Zeitannahme ist ungültig."))
    return redirect(f"{reverse('web:contribution')}?tage={days}")
