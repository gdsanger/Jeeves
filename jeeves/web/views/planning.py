"""The day plan (ADR 0121): free time from the calendar snapshot, priorities and the person's
fixed blocks. Reads and writes only through ``jeeves.orchestration.day_plan``."""

from __future__ import annotations

from datetime import date, timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.orchestration import day_plan
from jeeves.orchestration.models import DayPlanSettings, Todo


class SettingsForm(forms.ModelForm):
    class Meta:
        model = DayPlanSettings
        fields = [
            "work_start",
            "work_end",
            "workdays",
            "buffer_minutes",
            "focus_periods",
            "min_chunk_minutes",
        ]
        widgets = {
            "work_start": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "work_end": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "focus_periods": forms.TextInput(attrs={"placeholder": "09:00-11:00, 14:00-15:00"}),
        }
        help_texts = {
            "workdays": gettext_lazy("Ziffern der Wochentage, 1 = Montag, z. B. 12345."),
            "focus_periods": gettext_lazy("Diese Zeiten füllt der Plan zuerst."),
        }

    def clean_workdays(self):
        value = "".join(sorted(set(self.cleaned_data["workdays"])))
        if not value or any(c not in "1234567" for c in value):
            raise forms.ValidationError(_("Nur die Ziffern 1 bis 7."))
        return value

    def clean_focus_periods(self):
        value = self.cleaned_data["focus_periods"]
        try:
            day_plan.parse_periods(value)
        except ValueError as exc:
            raise forms.ValidationError(
                _("„%(part)s“ ist keine Zeitspanne wie 09:00-11:00.") % {"part": exc.args[0]}
            ) from exc
        return value

    def clean(self):
        data = super().clean()
        start, end = data.get("work_start"), data.get("work_end")
        if start and end and end <= start:
            raise forms.ValidationError(_("Das Arbeitsende liegt vor dem Beginn."))
        return data


class PinForm(forms.Form):
    day = forms.DateField()
    start = forms.TimeField()
    end = forms.TimeField()


def _day(value) -> date:
    today = timezone.localdate()
    if value == "morgen":
        return today + timedelta(days=1)
    return today


def _context(request, day: date, settings_form=None) -> dict:
    plan = day_plan.build(request.user, day)
    return {
        "nav": "todos",
        "plan": plan,
        "tomorrow": day != timezone.localdate(),
        "settings_form": settings_form
        or SettingsForm(instance=day_plan.settings_for(request.user)),
    }


@login_required
def day_plan_page(request):
    day = _day(request.GET.get("tag"))
    return render(request, "web/day_plan.html", _context(request, day))


@login_required
def day_plan_card(request):
    """The compact card (HTMX refresh)."""
    plan = day_plan.build(request.user)
    return render(request, "web/_day_plan.html", {"plan": plan})


@login_required
@require_POST
def day_plan_settings(request):
    form = SettingsForm(request.POST, instance=day_plan.settings_for(request.user))
    if form.is_valid():
        day_plan.save_settings(request.user, form.cleaned_data)
        messages.success(request, _("Arbeitszeiten gespeichert."))
        return redirect("web:day_plan")
    context = _context(request, timezone.localdate(), settings_form=form)
    return render(request, "web/day_plan.html", context, status=400)


def _back(request, day: date) -> str:
    path = reverse("web:day_plan")
    return path + ("?tag=morgen" if day != timezone.localdate() else "")


@login_required
@require_POST
def day_plan_pin(request, pk: int):
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    form = PinForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Bitte Beginn und Ende angeben."))
        return redirect("web:day_plan")
    data = form.cleaned_data
    try:
        day_plan.pin(request.user, todo, data["day"], data["start"], data["end"])
    except day_plan.DayPlanError as exc:
        if exc.reason == "not_open":
            raise Http404 from exc
        messages.error(request, _("Das Ende liegt vor dem Beginn."))
    else:
        messages.success(request, _("Block festgelegt. Neue Berechnungen planen darum herum."))
    return redirect(_back(request, data["day"]))


@login_required
@require_POST
def day_plan_unpin(request, pk: int):
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    try:
        day = date.fromisoformat(request.POST.get("day", ""))
    except ValueError as exc:
        raise Http404 from exc
    day_plan.unpin(request.user, todo, day)
    messages.success(request, _("Block gelöst."))
    return redirect(_back(request, day))
