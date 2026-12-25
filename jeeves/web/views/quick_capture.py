"""Quick capture (ADR 0124): one entry for text, photos, files and links, on the phone and the
desktop. Everything goes through ``jeeves.orchestration.capture``."""

from __future__ import annotations

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from jeeves.context.models import Matter
from jeeves.orchestration import capture as service
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration.models import Capture
from jeeves.storage.models import Upload

from ..forms import MultipleFileField, MultipleFileInput

PROBLEMS = {
    "empty": gettext_lazy("Für eine Aufgabe fehlt der Text."),
    "matter": gettext_lazy("Bitte einen Vorgang wählen oder einen Titel eintragen."),
    "files": gettext_lazy("Höchstens zehn Dateien auf einmal."),
    "too_large": gettext_lazy("Eine Datei ist zu groß."),
    "too_long": gettext_lazy("Der Text ist zu lang."),
    "id": gettext_lazy("Das Formular ist veraltet. Bitte noch einmal senden."),
}


class CaptureForm(forms.Form):
    capture_id = forms.UUIDField(widget=forms.HiddenInput)
    text = forms.CharField(
        label=gettext_lazy("Was ist los?"),
        required=False,
        max_length=service.TEXT_MAX,
        widget=forms.Textarea(
            attrs={
                "rows": 4,
                "autofocus": True,
                "autocapitalize": "sentences",
                "enterkeyhint": "done",
                "placeholder": gettext_lazy(
                    "Tippen oder diktieren (Mikrofon-Taste der Tastatur), z. B. „Morgen Anna "
                    "wegen Angebot anrufen“"
                ),
            }
        ),
    )
    link = forms.URLField(
        label=gettext_lazy("Link"),
        required=False,
        max_length=1000,
        assume_scheme="https",
        widget=forms.URLInput(attrs={"inputmode": "url", "placeholder": "https://…"}),
    )
    files = MultipleFileField(
        label=gettext_lazy("Fotos und Dateien"),
        required=False,
        widget=MultipleFileInput(attrs={"accept": "image/*,application/pdf,.doc,.docx,.xlsx"}),
    )
    shared = forms.CharField(required=False, widget=forms.HiddenInput)
    kind = forms.ChoiceField(
        label=gettext_lazy("Als"),
        choices=Capture.Kind.choices,
        initial=Capture.Kind.TODO,
        widget=forms.RadioSelect,
    )
    matter = forms.TypedChoiceField(
        label=gettext_lazy("Vorgang"), required=False, coerce=int, empty_value=None
    )
    matter_title = forms.CharField(
        label=gettext_lazy("oder neuer Vorgang"), required=False, max_length=200
    )
    due_on = forms.DateField(
        label=gettext_lazy("Fällig am"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    # Another app shared the text: the person did not write it.
    prefilled = forms.BooleanField(required=False, widget=forms.HiddenInput)
    people = forms.CharField(
        label=gettext_lazy("Personen"),
        required=False,
        max_length=500,
        widget=forms.TextInput(attrs={"placeholder": gettext_lazy("mit Komma getrennt")}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["matter"].choices = [("", _("— wählen —"))] + [
            (m.pk, m.title) for m in matter_service.open_matters(user)
        ]


def _shared(request, value: str) -> list[Upload]:
    ids = [int(v) for v in (value or "").split(",") if v.isdigit()][: service.FILES_MAX]
    return list(Upload.objects.filter(pk__in=ids, uploaded_by=request.user))


def _render(request, form, *, shared=(), status=200):
    return render(
        request,
        "web/capture.html",
        {
            "nav": "capture",
            "form": form,
            "shared": shared,
            "recent": service.recent(request.user),
            "share_files": settings.JEEVES_SHARE_FILES,
        },
        status=status,
    )


def _initial(request, **extra) -> dict:
    text = "\n".join(
        v.strip() for v in (request.GET.get("title", ""), request.GET.get("text", "")) if v.strip()
    )
    initial = {
        "capture_id": service.new_id(),
        "kind": request.GET.get("als") or Capture.Kind.TODO,
        "text": text,
        "link": request.GET.get("url", ""),
    }
    initial.update(extra)
    if initial["text"]:
        initial["prefilled"] = True
        found = service.infer(initial["text"], today=timezone.localdate())
        initial["due_on"] = found["due_on"]
        initial["people"] = ", ".join(found["people"])
    return initial


@login_required
def capture_page(request):
    if request.method != "POST":
        return _render(request, CaptureForm(initial=_initial(request), user=request.user))
    form = CaptureForm(request.POST, request.FILES, user=request.user)
    shared = _shared(request, request.POST.get("shared", ""))
    if not form.is_valid():
        return _render(request, form, shared=shared, status=400)
    data = form.cleaned_data
    matter = None
    if data["matter"]:
        matter = Matter.objects.filter(pk=data["matter"], on_behalf_of=request.user).first()
    try:
        capture, created = service.submit(
            data["capture_id"],
            by_user=request.user,
            kind=data["kind"],
            text=data["text"],
            link=data["link"],
            files=data["files"],
            shared=shared,
            due_on=data["due_on"],
            people=data["people"],
            matter=matter,
            matter_title=data["matter_title"],
            typed=not data["prefilled"],
        )
    except service.CaptureError as exc:
        form.add_error(None, PROBLEMS.get(exc.reason, _("Das ging nicht.")))
        return _render(request, form, shared=shared, status=400)
    if created:
        messages.success(request, _("Erfasst."))
    else:
        messages.info(request, _("Schon erfasst: nichts doppelt angelegt."))
    return redirect(reverse("web:capture") + f"?erfasst={capture.capture_id}")


@login_required
@require_POST
def capture_preview(request):
    """Inferred date and people for the review fields (HTMX). Only a proposal: the person's
    edits win, and the page stops asking once they changed a field."""
    found = service.infer(request.POST.get("text", ""), today=timezone.localdate())
    form = CaptureForm(
        initial={"due_on": found["due_on"], "people": ", ".join(found["people"])},
        user=request.user,
    )
    return render(request, "web/_capture_review.html", {"form": form})


@csrf_exempt
@login_required
@require_POST
def capture_share(request):
    """The share target for files (only with ``JEEVES_SHARE_FILES``): files are stored on
    arrival and handed to the capture page, nothing is created before the person sends it.
    The operating system posts without a CSRF token; the view therefore creates nothing, it
    only stores the shared files for the person's own capture form."""
    shared = []
    if settings.JEEVES_SHARE_FILES:
        shared = service.store_shared(request.FILES.getlist("files"), by_user=request.user)
    initial = {
        "capture_id": service.new_id(),
        "kind": Capture.Kind.NOTE if shared else Capture.Kind.TODO,
        "text": "\n".join(
            v.strip()
            for v in (request.POST.get("title", ""), request.POST.get("text", ""))
            if v.strip()
        ),
        "link": request.POST.get("url", "")[:1000],
        "shared": ",".join(str(u.pk) for u in shared),
    }
    if initial["text"]:
        initial["prefilled"] = True
        found = service.infer(initial["text"], today=timezone.localdate())
        initial["due_on"] = found["due_on"]
        initial["people"] = ", ".join(found["people"])
    return _render(request, CaptureForm(initial=initial, user=request.user), shared=shared)
