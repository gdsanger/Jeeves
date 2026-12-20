"""Brands (Erscheinungsbilder) and Word downloads (ADR 0089).

No business logic here: brand choice, saving and rendering go through
``jeeves.orchestration.office``.
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from jeeves.documents import word
from jeeves.documents.models import Brand
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration import office, sources
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import WebResearch

from ..forms import BrandForm

PROBLEMS = {
    "pick_brand": gettext_lazy("Bitte ein Erscheinungsbild wählen."),
    "unknown_brand": gettext_lazy("Dieses Erscheinungsbild gibt es nicht."),
    "reserved": gettext_lazy("„neutral“ ist das eingebaute Erscheinungsbild."),
    "logo_type": gettext_lazy("Das Logo muss PNG oder JPEG sein (SVG geht nicht in Word)."),
    "logo_too_large": gettext_lazy("Das Logo ist zu groß (höchstens 2 MB, 6000 Pixel)."),
    "logo_unreadable": gettext_lazy("Das Logo ist kein lesbares Bild."),
    "no_connection": gettext_lazy("Die KiGis-Verbindung ist nicht aktiv."),
    "tool_not_classified": gettext_lazy(
        "Das KiGis-Werkzeug mandant_ci_abrufen ist noch nicht als lesend eingestuft."
    ),
    "kigis_failed": gettext_lazy("KiGis hat nicht geantwortet."),
    "kigis_empty": gettext_lazy("KiGis hat kein CI-Profil geliefert."),
    "not_ready": gettext_lazy("Die Recherche hat noch keinen Bericht."),
    "no_summary": gettext_lazy("Der Vorgang hat noch keine Zusammenfassung."),
    "no_result": gettext_lazy("Dieses Ergebnis gibt es zu der Quelle nicht."),
    "not_offered": gettext_lazy("Diese Datei lässt sich nicht direkt umwandeln."),
    "too_large": gettext_lazy("Der Text ist zu groß für ein Dokument."),
}


def _problem(request, exc: orchestration.OfferError) -> None:
    messages.error(request, PROBLEMS.get(exc.reason, str(exc)))


def _download(filename: str, content: bytes) -> HttpResponse:
    response = HttpResponse(content, content_type=word.CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _brand_page(request, form, *, brand=None, status=200):
    return render(
        request,
        "web/brands.html",
        {
            "nav": "brands",
            "form": form,
            "brand": brand,
            "brands": office.brands(),
            "neutral": office.NEUTRAL,
        },
        status=status,
    )


def _save(request, form, brand):
    if not form.is_valid():
        return None
    try:
        return office.save_brand(
            brand=brand,
            fields=form.cleaned_data,
            by_user=request.user,
            logo=form.cleaned_data.get("logo"),
            remove_logo=form.cleaned_data.get("remove_logo", False),
        )
    except orchestration.OfferError as exc:
        form.add_error("logo" if exc.reason.startswith("logo") else None, PROBLEMS[exc.reason])
    except ValidationError as exc:
        form.add_error(None, exc)
    return None


def _kigis_initial(request) -> dict:
    if request.GET.get("kigis") != "1":
        return {}
    try:
        values = office.kigis_values(by_user=request.user)
    except orchestration.OfferError as exc:
        _problem(request, exc)
        return {}
    messages.info(request, _("Aus KiGis übernommen. Prüfen und speichern."))
    return values


@login_required
def brands(request):
    if request.method == "POST":
        form = BrandForm(request.POST, request.FILES)
        saved = _save(request, form, None)
        if saved is not None:
            messages.success(request, _("Erscheinungsbild angelegt."))
            return redirect("web:brand", pk=saved.pk)
        return _brand_page(request, form, status=400)
    return _brand_page(request, BrandForm(initial=_kigis_initial(request)))


@login_required
def brand(request, pk: int):
    item = get_object_or_404(Brand, pk=pk)
    if request.method == "POST":
        form = BrandForm(request.POST, request.FILES, instance=item)
        saved = _save(request, form, item)
        if saved is not None:
            messages.success(request, _("Erscheinungsbild gespeichert."))
            return redirect("web:brand", pk=saved.pk)
        return _brand_page(request, form, brand=item, status=400)
    return _brand_page(
        request, BrandForm(instance=item, initial=_kigis_initial(request)), brand=item
    )


@login_required
def brand_sample(request, label: str):
    try:
        filename, content = office.sample_word(office.resolve(label))
    except orchestration.OfferError:
        raise Http404 from None
    return _download(filename, content)


@login_required
def brand_logo(request, pk: int):
    item = get_object_or_404(Brand, pk=pk)
    data = word.logo_bytes(item)
    if data is None:
        raise Http404
    response = HttpResponse(data[0], content_type=item.logo.content_type or "image/png")
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def research_word(request, pk: int):
    item = get_object_or_404(WebResearch, pk=pk, on_behalf_of=request.user)
    try:
        filename, content = office.research_word(item, office.resolve(request.GET.get("marke")))
    except orchestration.OfferError as exc:
        _problem(request, exc)
        return redirect("web:research", pk=pk)
    return _download(filename, content)


@login_required
def matter_word(request, pk: int):
    matter = matter_service.get(pk, request.user)
    if matter is None:
        raise Http404
    try:
        filename, content = office.matter_word(matter, office.resolve(request.GET.get("marke")))
    except orchestration.OfferError as exc:
        _problem(request, exc)
        return redirect("web:matter", pk=pk)
    return _download(filename, content)


@login_required
def matter_letter_word(request, pk: int, run_id: int):
    """A letter written on the matter as Word (ADR 0108); the run must belong to the matter."""
    matter = matter_service.get(pk, request.user)
    if matter is None:
        raise Http404
    try:
        filename, content = office.matter_letter_word(matter, run_id)
    except orchestration.OfferError as exc:
        _problem(request, exc)
        return redirect("web:matter", pk=pk)
    return _download(filename, content)


def _source(urn: str):
    source = sources.get(urn)
    if source is None:
        raise Http404
    return source


def _source_download(request, source, build):
    try:
        filename, content = build()
    except orchestration.OfferError as exc:
        _problem(request, exc)
        return redirect("web:source", urn=source.urn)
    return _download(filename, content)


@login_required
def source_letter_word(request, urn: str, run_id: int):
    source = _source(urn)
    return _source_download(request, source, lambda: office.letter_word(source, run_id))


@login_required
def source_word(request, urn: str):
    source = _source(urn)
    return _source_download(
        request,
        source,
        lambda: office.upload_word(source, office.resolve(request.GET.get("marke"))),
    )


@login_required
def source_structured_word(request, urn: str, run_id: int):
    source = _source(urn)
    return _source_download(
        request,
        source,
        lambda: office.structured_word(source, run_id, office.resolve(request.GET.get("marke"))),
    )
