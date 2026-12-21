"""Review confirmed observations and combine their groups."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_safe

from jeeves.orchestration import capability_assessments as assessments
from jeeves.orchestration import capability_observations as observations
from jeeves.orchestration import improvements
from jeeves.orchestration.models import CapabilityGap, Task

SOURCE_URLS = {
    "case": "web:case",
    "matter": "web:matter",
    "support": "web:support_case",
    "proposal": "web:proposal",
}


class ConfirmForm(forms.Form):
    title = forms.CharField(max_length=observations.TITLE_LIMIT, required=False)
    group = forms.IntegerField(min_value=1, max_value=2**63 - 1, required=False)
    override = forms.BooleanField(required=False)

    def clean(self):
        data = super().clean()
        if bool(data.get("title")) == bool(data.get("group")):
            raise forms.ValidationError(_("Gib einen Titel ein oder wähle einen Eintrag."))
        return data


class MergeForm(forms.Form):
    target = forms.IntegerField(min_value=1, max_value=2**63 - 1)


@login_required
@require_POST
def confirm(request, task_id):
    task = get_object_or_404(Task, pk=task_id, on_behalf_of=request.user)
    urn = observations.source_urn(task)
    if urn is None:
        raise Http404
    form = ConfirmForm(request.POST)
    if form.is_valid():
        try:
            row = observations.confirm(
                task.pk,
                user=request.user,
                title=form.cleaned_data["title"],
                group_id=form.cleaned_data["group"],
                override=form.cleaned_data["override"],
            )
        except observations.ObservationError:
            messages.error(request, _("Dieser Befund konnte nicht gesammelt werden."))
        else:
            return redirect("web:capability_gap", pk=row.gap_id)
    else:
        messages.error(request, _("Gib einen Titel ein oder wähle einen Eintrag."))
    return redirect("web:capability_check", kind=urn.type, pk=urn.id)


@login_required
@require_safe
def index(request):
    page = Paginator(observations.overview(request.user), 30).get_page(request.GET.get("seite"))
    return render(request, "web/capability_gaps.html", {"page": page})


@login_required
@require_safe
def detail(request, pk):
    group = get_object_or_404(CapabilityGap, pk=pk, on_behalf_of=request.user)
    if group.merged_into_id:
        return redirect("web:capability_gap", pk=group.merged_into_id)
    per_page = 30
    page = Paginator(group.observations.filter(task__on_behalf_of=request.user), per_page).get_page(
        request.GET.get("seite")
    )
    rows = observations.evidence(group, request.user, offset=(page.number - 1) * per_page)
    _source_links(rows)
    task = assessments.latest(group, request.user)
    result = task.result if task is not None and task.status == Task.Status.DONE else {}
    refs = result.get("impact", {}).get("observation_ids", [])
    supporting = observations.evidence(group, request.user, ids=refs) if refs else []
    _source_links(supporting)
    return render(
        request,
        "web/capability_gap.html",
        {
            "group": group,
            "improvement": improvements.preferred(group, request.user),
            "rows": rows,
            "page": page,
            "frequency": assessments.frequency(group),
            "window_days": assessments.WINDOW_DAYS,
            "assessment": result,
            "assessment_running": task is not None and task.status in Task.OPEN,
            "assessment_failed": task is not None
            and task.status
            in (
                Task.Status.FAILED,
                Task.Status.CANCELLED,
            ),
            "assessment_stale": bool(result) and assessments.is_stale(group, result),
            "supporting": supporting,
            "targets": observations.groups(request.user).exclude(pk=group.pk),
        },
    )


def _source_links(rows):
    for row in rows:
        row["url"] = (
            reverse(SOURCE_URLS[row["kind"]], args=[row["source"].pk]) if row["source"] else ""
        )


@login_required
@require_POST
def assess(request, pk):
    group = get_object_or_404(CapabilityGap, pk=pk, on_behalf_of=request.user)
    if group.merged_into_id is None and assessments.start(group.pk, user=request.user) is None:
        messages.error(request, _("Für die Bewertung fehlt ein bestätigter Befund."))
    return redirect("web:capability_gap", pk=group.merged_into_id or group.pk)


@login_required
@require_POST
def merge(request, pk):
    form = MergeForm(request.POST)
    if form.is_valid():
        try:
            group = observations.merge(pk, form.cleaned_data["target"], user=request.user)
        except observations.ObservationError as exc:
            raise Http404 from exc
        return redirect("web:capability_gap", pk=group.pk)
    messages.error(request, _("Wähle einen Eintrag zum Zusammenführen."))
    return redirect("web:capability_gap", pk=pk)
