"""Promises ("Zusagen", ADR 0119): lists, detail with history, and the person's changes.
Everything goes through ``jeeves.orchestration.commitments``."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.connections.models import SentMail
from jeeves.context.models import Matter
from jeeves.orchestration import commitment_candidates as candidates
from jeeves.orchestration import commitments as service
from jeeves.orchestration.models import Commitment, CommitmentCandidate


class CommitmentForm(forms.Form):
    direction = forms.ChoiceField(choices=Commitment.Direction.choices)
    what = forms.CharField(max_length=300)
    counterparty = forms.CharField(max_length=200)
    due_on = forms.DateField(required=False)
    confirmed = forms.BooleanField(required=False)
    matter = forms.IntegerField(required=False)
    sent_mail = forms.IntegerField(required=False)
    source_urn = forms.CharField(max_length=200, required=False)
    note = forms.CharField(required=False, widget=forms.Textarea)


class RescheduleForm(forms.Form):
    due_on = forms.DateField(required=False, label=gettext_lazy("Neues Datum"))
    note = forms.CharField(max_length=300, required=False)


def _get(request, pk: int) -> Commitment:
    commitment = service.get(pk, request.user)
    if commitment is None:
        raise Http404
    return commitment


@login_required
def commitments_page(request):
    if request.method == "POST":
        form = CommitmentForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            matter = sent = None
            if data["matter"]:
                matter = Matter.objects.filter(pk=data["matter"], on_behalf_of=request.user).first()
            if data["sent_mail"]:
                sent = SentMail.objects.filter(pk=data["sent_mail"]).first()
            try:
                commitment = service.create(
                    by_user=request.user,
                    direction=data["direction"],
                    what=data["what"],
                    counterparty=data["counterparty"],
                    due_on=data["due_on"],
                    confirmed=data["confirmed"],
                    source_urn=data["source_urn"] or (str(matter.urn) if matter else ""),
                    matter=matter,
                    sent_mail=sent,
                    note=data["note"],
                )
            except service.CommitmentError:
                messages.error(request, _("Die Zusage ist unvollständig."))
            else:
                messages.success(request, _("Zusage gespeichert."))
                if matter is not None:
                    return redirect("web:matter", pk=matter.pk)
                return redirect("web:commitment", pk=commitment.pk)
        else:
            messages.error(request, _("Die Zusage ist unvollständig."))
        if data_matter := request.POST.get("matter"):
            if data_matter.isdigit():
                return redirect("web:matter", pk=int(data_matter))
        return redirect("web:commitments")
    return render(
        request,
        "web/commitments.html",
        {
            "nav": "todos",
            "lists": service.lists(request.user),
            "candidates": candidates.open_candidates(request.user),
            "pilot": candidates.pilot(request.user),
        },
    )


@login_required
def commitment_detail(request, pk: int):
    commitment = _get(request, pk)
    return render(
        request,
        "web/commitment.html",
        {
            "nav": "todos",
            "z": commitment,
            "events": commitment.events.select_related("by_user"),
            "reschedule_form": RescheduleForm(initial={"due_on": commitment.due_on}),
        },
    )


ACTIONS = {
    "bestaetigen": lambda c, r: service.confirm(c, by_user=r.user),
    "erfuellt": lambda c, r: service.complete(c, by_user=r.user, note=r.POST.get("note", "")),
    "entfaellt": lambda c, r: service.cancel(c, by_user=r.user, note=r.POST.get("note", "")),
    "wieder-oeffnen": lambda c, r: service.reopen(c, by_user=r.user),
    "aufgabe": lambda c, r: service.to_todo(c, by_user=r.user),
}


@login_required
@require_POST
def commitment_action(request, pk: int, action: str):
    commitment = _get(request, pk)
    try:
        if action == "verschieben":
            form = RescheduleForm(request.POST)
            if not form.is_valid():
                messages.error(request, _("Das Datum ist ungültig."))
                return redirect("web:commitment", pk=pk)
            service.reschedule(
                commitment,
                form.cleaned_data["due_on"],
                by_user=request.user,
                note=form.cleaned_data["note"],
            )
        elif action == "bearbeiten":
            service.edit(
                commitment,
                by_user=request.user,
                what=request.POST.get("what", ""),
                counterparty=request.POST.get("counterparty", ""),
                note=request.POST.get("note", ""),
            )
        elif action in ACTIONS:
            ACTIONS[action](commitment, request)
        else:
            raise Http404
    except service.CommitmentError:
        messages.error(request, _("Das geht in diesem Zustand nicht."))
    else:
        messages.success(request, _("Gespeichert."))
    return redirect("web:commitment", pk=pk)


def _back(source_urn: str):
    if source_urn.startswith("jeeves:sent_mail:"):
        return redirect("web:follow_ups")
    if source_urn.startswith("jeeves:mail:"):
        return redirect("web:source", urn=source_urn)
    return redirect("web:commitments")


@login_required
@require_POST
def commitment_extract(request):
    """A click on a mail: look for promises in it (ADR 0120). Suggestions only."""
    source_urn = request.POST.get("source_urn", "").strip()[:200]
    try:
        candidates.extract(source_urn, by_user=request.user)
    except candidates.CandidateError:
        messages.error(request, _("In dieser Mail kann ich nicht nach Zusagen suchen."))
    else:
        messages.success(
            request,
            _("Ich suche nach Zusagen. Vorschläge erscheinen hier und unter „Zusagen“."),
        )
    return _back(source_urn)


@login_required
@require_POST
def commitment_candidate(request, pk: int, action: str):
    candidate = CommitmentCandidate.objects.filter(pk=pk, on_behalf_of=request.user).first()
    if candidate is None:
        raise Http404
    try:
        if action == "uebernehmen":
            commitment = candidates.confirm(candidate, by_user=request.user)
        elif action == "aendern":
            form = CommitmentForm({**request.POST.dict(), "confirmed": "1"})
            if not form.is_valid():
                messages.error(request, _("Die Zusage ist unvollständig."))
                return redirect("web:commitments")
            data = form.cleaned_data
            commitment = candidates.confirm(
                candidate,
                by_user=request.user,
                what=data["what"],
                counterparty=data["counterparty"],
                direction=data["direction"],
                due_on=data["due_on"],
                due_given=True,
            )
        elif action == "verknuepfen":
            target = service.get(int(request.POST.get("commitment") or 0), request.user)
            if target is None:
                messages.error(request, _("Diese Zusage gibt es nicht."))
                return redirect("web:commitments")
            candidates.link(candidate, target, by_user=request.user)
            commitment = target
        elif action == "verwerfen":
            candidates.dismiss(candidate, by_user=request.user)
            messages.success(request, _("Vorschlag verworfen."))
            return redirect("web:commitments")
        else:
            raise Http404
    except (candidates.CandidateError, ValueError):
        messages.error(request, _("Das geht nicht mehr."))
        return redirect("web:commitments")
    messages.success(request, _("Zusage übernommen."))
    return redirect("web:commitment", pk=commitment.pk)
