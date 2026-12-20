"""Pages of the web research (ADR 0087): start, report, follow-ups and downloads.

No business logic here: everything goes through ``jeeves.orchestration.web_research``.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.orchestration import office, web_research
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import WebResearch

from .. import exports
from ..forms import WebResearchForm, WebResearchIssueForm

PROBLEMS = {
    "disabled": gettext_lazy("Web-Recherchen sind ausgeschaltet."),
    "bad_url": gettext_lazy("Eine der Adressen ist keine öffentliche https-Adresse."),
    "too_many_urls": gettext_lazy("Höchstens zehn Adressen."),
    "limits": gettext_lazy("Runden oder Seiten außerhalb der Grenzen."),
    "matter": gettext_lazy("Diesen Vorgang gibt es nicht."),
    "source": gettext_lazy("Eine der Quellen gibt es im Kontext nicht mehr."),
    "too_many_sources": gettext_lazy("Höchstens fünf Quellen."),
    "too_long": gettext_lazy("Frage oder Hintergrund ist zu lang."),
    "not_ready": gettext_lazy("Die Recherche hat noch keinen Bericht."),
    "already": gettext_lazy("Daraus ist schon eine Aufgabe entstanden."),
    "agira_unavailable": gettext_lazy("Agira ist gerade nicht erreichbar oder nicht eingestuft."),
    "agira_project": gettext_lazy("Dieses Agira-Projekt kennt Agira nicht."),
    "agira_type": gettext_lazy("Diesen Typ kennt Agira nicht."),
    "pick": gettext_lazy("Bitte Projekt und Typ wählen."),
    "unknown_tool": gettext_lazy("Agiras create_item ist noch nicht im Werkzeugkatalog."),
    "already_proposed": gettext_lazy("Das Issue ist schon vorgeschlagen."),
}

ERRORS = {
    "no_report": gettext_lazy("Die Recherche hat keinen Bericht geliefert."),
    "step_limit": gettext_lazy("Die Schrittgrenze des Agenten war erreicht."),
    "cost_limit": gettext_lazy("Die Kostengrenze des Agenten war erreicht."),
    "budget_exceeded": gettext_lazy("Das KI-Monatsbudget ist aufgebraucht."),
    "no_price": gettext_lazy("Für ein Modell fehlt der Preis."),
    "timeout": gettext_lazy("Ein Schritt hat zu lange gedauert."),
    "cancelled": gettext_lazy("Abgebrochen."),
    "decision_unreadable": gettext_lazy("Der Agent hat unlesbar geantwortet."),
}

REFUSALS = {
    "robots": gettext_lazy("robots.txt verbietet es"),
    "blocked_address": gettext_lazy("Adresse im eigenen Netz"),
    "timeout": gettext_lazy("Zeitüberschreitung"),
    "too_large": gettext_lazy("zu groß"),
    "content_type": gettext_lazy("Dateityp nicht lesbar (kein Text, HTML oder PDF)"),
    "no_text": gettext_lazy("kein lesbarer Text"),
    "dns": gettext_lazy("Name nicht auflösbar"),
    "redirects": gettext_lazy("zu viele Weiterleitungen"),
}


def _problem(request, exc: orchestration.OfferError) -> None:
    messages.error(request, PROBLEMS.get(exc.reason, str(exc)))


def _mine(request, pk: int) -> WebResearch:
    return get_object_or_404(WebResearch, pk=pk, on_behalf_of=request.user)


@login_required
def research_list(request):
    if request.method == "POST":
        matters, sources = web_research.background_choices(
            request.user, request.POST.getlist("source_urns")
        )
        form = WebResearchForm(request.POST, matters=matters, sources=sources)
        if form.is_valid():
            try:
                research = web_research.start(by_user=request.user, **form.cleaned_data)
            except orchestration.OfferError as exc:
                _problem(request, exc)
            else:
                messages.success(request, _("Sehr wohl, ich recherchiere."))
                return redirect("web:research", pk=research.pk)
    else:
        # Started from a matter (``?vorgang=``) or a source (``?quelle=``): prefilled background.
        matters, sources = web_research.background_choices(
            request.user, request.GET.getlist("quelle")
        )
        matter = request.GET.get("vorgang", "")
        if matter and not any(str(m.pk) == matter for m in matters):
            matter = ""
        form = WebResearchForm(
            matters=matters,
            sources=sources,
            initial={"matter": matter, "source_urns": [s.urn for s in sources]},
        )
    items = list(WebResearch.objects.filter(on_behalf_of=request.user)[:100])
    for item in items:
        web_research.refresh(item)
    return render(
        request,
        "web/researches.html",
        {
            "nav": "research",
            "form": form,
            "running": [r for r in items if r.status == WebResearch.Status.RUNNING],
            "done": [r for r in items if r.status != WebResearch.Status.RUNNING],
        },
        status=400 if form.errors else 200,
    )


@login_required
def research(request, pk: int):
    item = web_research.refresh(_mine(request, pk))
    issue_form = None
    choices = {}
    if item.status == WebResearch.Status.READY and request.GET.get("issue") == "1":
        # Agira's lists are read only when the person opens the picker.
        choices = web_research.issue_choices(request.user)
        if isinstance(choices["projects"], list) and isinstance(choices["types"], list):
            issue_form = WebResearchIssueForm(
                projects=choices["projects"],
                types=choices["types"],
                initial={"title": item.display_title},
            )
    refused = list(web_research.refused(item))
    for source in refused:
        source.reason = REFUSALS.get(source.error_type, source.error_type)
    return render(
        request,
        "web/research.html",
        {
            "nav": "research",
            "research": item,
            "pages": web_research.pages(item),
            "queries": web_research.queries(item),
            "refused": refused,
            "rounds": web_research.rounds(item),
            "issue_form": issue_form,
            "matter": web_research.matter_of(item),
            "background_sources": web_research.background_choices(request.user, item.source_urns)[
                1
            ],
            "issue_problem": next((v for v in choices.values() if isinstance(v, str)), ""),
            "issue_proposal": web_research.issue_proposal(item),
            "error_text": ERRORS.get(item.error_type, item.error_type),
            "formats": list(exports.FORMATS),
            "word_brands": office.brands(),
            "word_brand": office.suggested(item.contexts),
        },
    )


@login_required
@require_POST
def research_action(request, pk: int, action: str):
    item = _mine(request, pk)
    try:
        if action == "archivieren":
            web_research.archive(item, by_user=request.user)
            messages.success(request, _("Im Kontext abgelegt; die Suche findet den Bericht."))
        elif action == "aufgabe":
            todo = web_research.to_todo(item, by_user=request.user)
            messages.success(request, _("Als Aufgabe erfasst."))
            return redirect("web:todo", pk=todo.pk)
        elif action == "issue":
            lists = web_research.issue_choices(request.user)
            form = WebResearchIssueForm(
                request.POST,
                projects=lists["projects"] if isinstance(lists["projects"], list) else [],
                types=lists["types"] if isinstance(lists["types"], list) else [],
            )
            if not form.is_valid():
                messages.error(request, PROBLEMS["pick"])
                return redirect(reverse("web:research", args=[item.pk]) + "?issue=1#issue")
            proposal = web_research.propose_issue(
                item,
                by_user=request.user,
                project=form.cleaned_data["project"],
                item_type=form.cleaned_data["item_type"],
                title=form.cleaned_data["title"],
            )
            messages.success(request, _("Issue vorgeschlagen: bitte prüfen und freigeben."))
            return redirect("web:proposal", pk=proposal.pk)
        elif action == "mail":
            web_research.mail_initial(item)
            return redirect(reverse("web:mail_new") + "?" + urlencode({"recherche": item.pk}))
        elif action == "nochmal":
            new = web_research.again(item, by_user=request.user)
            messages.success(request, _("Sehr wohl, ich recherchiere noch einmal."))
            return redirect("web:research", pk=new.pk)
        else:
            raise Http404
    except orchestration.OfferError as exc:
        _problem(request, exc)
    return redirect("web:research", pk=item.pk)


@login_required
def research_export(request, pk: int, fmt: str):
    item = _mine(request, pk)
    if fmt not in exports.FORMATS or item.status != WebResearch.Status.READY:
        raise Http404
    title = item.display_title
    response = HttpResponse(
        exports.render(fmt, title, web_research.markdown(item)), content_type=exports.FORMATS[fmt]
    )
    response["Content-Disposition"] = f'attachment; filename="{exports.filename(title, fmt)}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
