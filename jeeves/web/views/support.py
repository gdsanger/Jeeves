"""Support pages (ADR 0057, ADR 0078): the support area, a case, its follow-ups and the
support rules (ADR 0086).

No business logic here: everything goes through ``jeeves.orchestration.support``,
``support_agira`` and ``support_rules``.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.approvals.models import Proposal
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration import outgoing_mail, support, support_agira, support_rules
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import SupportCase

from ..forms import (
    SupportAgiraLinkForm,
    SupportAnswerMailForm,
    SupportAskForm,
    SupportCaseForm,
    SupportNewForm,
    SupportRuleForm,
)

SUPPORT_PROBLEMS = {
    "disabled": gettext_lazy("Support-Fälle sind ausgeschaltet."),
    "invalid_source": gettext_lazy("Diese Quelle ist unbekannt."),
    "unknown_source": gettext_lazy("Diese Quelle kennt Jeeves nicht (mehr)."),
    "busy": gettext_lazy("Der Fall wird gerade ausgearbeitet."),
    "closed": gettext_lazy("Der Fall ist abgeschlossen."),
    "not_ready": gettext_lazy("Der Fall ist noch nicht fertig ausgearbeitet."),
    "no_question": gettext_lazy("Für die Code-Recherche fehlt die Frage."),
    "already_running": gettext_lazy("Die Code-Recherche läuft schon."),
    "missing_rule": gettext_lazy(
        "Keine Regel nennt die Ziele für dieses Produkt. Lege unten eine Regel an."
    ),
    "not_configured": gettext_lazy(
        "Die Code-Recherche ist nicht eingerichtet: GitHub-Verbindung (nur lesend) oder "
        "API-Schlüssel fehlt."
    ),
    "no_title": gettext_lazy("Das Issue braucht einen Titel."),
    "already_proposed": gettext_lazy("Das liegt schon als Vorschlag im Eingang."),
    "unknown_tool": gettext_lazy("Das Werkzeug ist nicht im Katalog (Werkzeuge abgleichen)."),
    "not_mail": gettext_lazy("Nur eine Mail lässt sich beantworten."),
    "no_answer": gettext_lazy("Der Antwortentwurf ist leer."),
    "no_sender": gettext_lazy("Die Mail hat keinen lesbaren Absender."),
    "no_result": gettext_lazy("Es gibt noch kein Ergebnis der Code-Recherche."),
    "already_taken": gettext_lazy("Das Ergebnis steht schon im Issue-Entwurf."),
}


SUPPORT_ERRORS = {
    "unclear": gettext_lazy("Die Quelle ist keine Anfrage oder zu dünn für eine Einschätzung."),
    "timeout": gettext_lazy("Das hat zu lange gedauert und wurde abgebrochen."),
    "budget_exceeded": gettext_lazy("Das monatliche KI-Budget ist aufgebraucht."),
    "no_price": gettext_lazy("Für das Modell fehlt ein Preis in der Preistabelle."),
    "not_configured": gettext_lazy("Der KI-Zugang ist nicht eingerichtet (API-Schlüssel fehlt)."),
    "github_not_configured": gettext_lazy("Die GitHub-Verbindung (nur lesend) fehlt."),
    "clone_failed": gettext_lazy(
        "Das Repository ließ sich nicht holen (Token, Name oder Zugriff prüfen)."
    ),
    "clone_timeout": gettext_lazy("Das Holen des Repositorys hat zu lange gedauert."),
    "invalid_repo": gettext_lazy("Der Repository-Name in der Regel ist ungültig."),
    "error_max_turns": gettext_lazy("Die Recherche hat die Höchstzahl an Schritten erreicht."),
    "error_max_budget_usd": gettext_lazy("Die Recherche hat ihr Kostenlimit erreicht."),
    "unreadable_output": gettext_lazy(
        "Claude Code hat keine Antwort im erwarteten Format geliefert (Details unten)."
    ),
    "model_unclear": gettext_lazy(
        "Claude Code hat recherchiert, aber selbst kein klares Ergebnis gefunden."
    ),
    "error_max_structured_output_retries": gettext_lazy(
        "Claude Code konnte seine Antwort nicht im erwarteten Format abgeben (Details unten)."
    ),
    "error_during_execution": gettext_lazy("Die Sitzung ist mit einem Fehler abgebrochen."),
    "session_failed": gettext_lazy("Die Sitzung ist abgebrochen (Claude Code)."),
    "interrupted": gettext_lazy("Die Recherche wurde durch einen Neustart unterbrochen."),
}


def _support_problem(request, exc: orchestration.OfferError) -> None:
    messages.error(request, SUPPORT_PROBLEMS.get(exc.reason, str(exc)))


def _support_rule_url(case: SupportCase) -> str:
    """Where the rule a case still lacks is made (ADR 0086): the product's support rule if there
    is one, else the support rules page prefilled with the product."""
    existing = support_rules.for_product(case.product)
    if existing is not None:
        return reverse("web:support_rule", args=[existing.pk])
    url = reverse("web:support_rules")
    return f"{url}?{urlencode({'produkt': case.product})}#neu" if case.product else f"{url}#neu"


SUPPORT_RULE_PROBLEMS = {
    "product": gettext_lazy("Das Produkt fehlt oder ist zu lang."),
    "duplicate": gettext_lazy("Für dieses Produkt gibt es schon eine Regel."),
    "agira_unavailable": gettext_lazy("Die Agira-Projekte sind gerade nicht abrufbar."),
    "agira_project": gettext_lazy("Dieses Agira-Projekt kennt Agira nicht."),
    "agira_type": gettext_lazy("Diesen Issue-Typ kennt Agira nicht."),
    "github_repo": gettext_lazy("Das Repository muss die Form owner/repo haben."),
    "github_ref": gettext_lazy("Dieser Branch-Name ist ungültig."),
    "issue_target": gettext_lazy("Unbekanntes Ziel für Issues."),
    "not_managed": gettext_lazy("Diese Regel wird im Admin gepflegt."),
}


def _support_rule_form(lists: dict, data=None, initial=None) -> SupportRuleForm:
    projects, types = lists["projects"], lists["types"]
    return SupportRuleForm(
        data,
        initial=initial,
        projects=projects if isinstance(projects, list) else [],
        types=types if isinstance(types, list) else None,
    )


def _support_rule_save(request, form: SupportRuleForm, lists: dict, rule=None):
    """Save the form; on a refusal the reason goes onto the form and ``None`` comes back."""
    if not form.is_valid():
        return None
    try:
        return support_rules.save(by_user=request.user, rule=rule, lists=lists, **form.cleaned_data)
    except support_rules.SupportRuleError as exc:
        field = exc.reason if exc.reason in form.fields else None
        form.add_error(field, SUPPORT_RULE_PROBLEMS.get(exc.reason, str(exc)))
        return None


def _support_rules_page(request, form, lists: dict, *, editing=None):
    projects = lists["projects"]
    return render(
        request,
        "web/support_rules.html",
        {
            "nav": "support",
            "rows": support_rules.labels(support_rules.rules(), lists),
            "form": form,
            "editing": editing,
            "projects_problem": projects if isinstance(projects, str) else "",
            "types_problem": lists["types"] if isinstance(lists["types"], str) else "",
            "repos": sorted(
                {p["github_repo"] for p in projects if p["github_repo"]}
                if isinstance(projects, list)
                else set(),
                key=str.lower,
            ),
            "skill": support.skill_name(),
        },
    )


@login_required
def support_rule_list(request):
    """Support rules in the app (ADR 0086): which Agira project, issue type and repository a
    product's cases go to. Agira's lists are read when this page opens, never elsewhere."""
    lists = support_rules.choices(request.user)
    if request.method == "POST":
        form = _support_rule_form(lists, request.POST)
        saved = _support_rule_save(request, form, lists)
        if saved is not None:
            messages.success(request, _("Regel für „%(p)s“ angelegt.") % {"p": saved.product})
            return redirect("web:support_rules")
    else:
        product = request.GET.get("produkt", "")[:100]
        form = _support_rule_form(lists, initial={"product": product, "enabled": True})
    return _support_rules_page(request, form, lists)


@login_required
def support_rule(request, pk: int):
    item = support_rules.get(pk)
    if item is None or not item.managed:
        raise Http404
    lists = support_rules.choices(request.user)
    if request.method == "POST":
        form = _support_rule_form(lists, request.POST)
        saved = _support_rule_save(request, form, lists, rule=item)
        if saved is not None:
            messages.success(request, _("Gespeichert."))
            return redirect("web:support_rules")
    else:
        form = _support_rule_form(
            lists,
            initial={
                "product": item.product,
                "agira_project": item.agira_project,
                "agira_type": item.agira_type,
                "github_repo": item.github_repo,
                "github_ref": item.github_ref,
                "issue_target": item.issue_target,
                "enabled": item.enabled,
            },
        )
    return _support_rules_page(request, form, lists, editing=item)


@login_required
@require_POST
def support_rule_action(request, pk: int, action: str):
    item = support_rules.get(pk)
    if item is None or not item.managed or action not in ("aktivieren", "pausieren", "loeschen"):
        raise Http404
    try:
        if action == "loeschen":
            if request.POST.get("confirm") != "1":
                messages.error(request, _("Zum Löschen bitte bestätigen."))
                return redirect("web:support_rule", pk=pk)
            support_rules.delete(item, by_user=request.user)
            messages.success(request, _("Regel gelöscht."))
        else:
            support_rules.set_enabled(item, action == "aktivieren", by_user=request.user)
    except support_rules.SupportRuleError as exc:
        messages.error(request, SUPPORT_RULE_PROBLEMS.get(exc.reason, str(exc)))
    return redirect("web:support_rules")


# Pages a failed start may lead back to (names only, never a URL from the request).
SUPPORT_BACK = ("web:mail", "web:support_cases", "web:context", "web:home")


def _support_new_form(request, data=None, files=None):
    return SupportNewForm(data, files, matters=matter_service.open_matters(request.user))


@login_required
def support_cases(request):
    """The support area (ADR 0078): start a case directly, and the cases as a work list."""
    if request.method == "POST":
        form = _support_new_form(request, request.POST, request.FILES)
        if form.is_valid():
            data = form.cleaned_data
            try:
                case = support.create(
                    data["text"],
                    by_user=request.user,
                    product=data["product"],
                    files=data["files"],
                    matter_urn=data["matter"],
                    agira_item=data["agira_item"],
                )
            except orchestration.OfferError as exc:
                _support_problem(request, exc)
            else:
                messages.success(request, _("Sehr wohl, ich arbeite den Fall aus."))
                return redirect("web:support_case", pk=case.pk)
    else:
        form = _support_new_form(request)
    cases = list(SupportCase.objects.filter(on_behalf_of=request.user)[:200])
    open_cases = [c for c in cases if c.is_open]
    closed = [c for c in cases if not c.is_open][:30]
    totals = support.costs_by_case(open_cases + closed)
    for case in open_cases + closed:
        case.cost_total = totals.get(case.pk)
    busy = [
        c
        for c in open_cases
        if c.status == SupportCase.Status.ANALYSING or c.research == SupportCase.Research.RUNNING
    ]
    waiting = [c for c in open_cases if c not in busy]
    return render(
        request,
        "web/support_cases.html",
        {
            "nav": "support",
            "form": form,
            "products": support.known_products(),
            "waiting": waiting,
            "busy": busy,
            "open": open_cases,
            "closed": closed,
            "open_costs": sum((c.cost_total or 0 for c in open_cases), 0),
        },
    )


@login_required
@require_POST
def support_start(request):
    try:
        case = support.start(request.POST.get("source_urn", ""), by_user=request.user)
    except orchestration.OfferError as exc:
        _support_problem(request, exc)
        back = request.POST.get("next")
        return redirect(back if back in SUPPORT_BACK else "web:support_cases")
    return redirect("web:support_case", pk=case.pk)


@login_required
def support_case(request, pk: int):
    case = get_object_or_404(SupportCase, pk=pk, on_behalf_of=request.user)
    # Code links the issue the case's proposal created; a database read, never a call to Agira.
    support_agira.link_created_issue(case)
    if request.method == "POST":
        form = SupportCaseForm(request.POST, instance=SupportCase.objects.get(pk=case.pk))
        if form.is_valid():
            try:
                support.update(case, by_user=request.user, **form.cleaned_data)
            except orchestration.OfferError as exc:
                _support_problem(request, exc)
            else:
                messages.success(request, _("Gespeichert."))
            return redirect("web:support_case", pk=case.pk)
    else:
        form = SupportCaseForm(instance=case)
    missing = support.missing_rule(case) if case.status == SupportCase.Status.READY else []
    issue_target = support.issue_target(support.targets(case))
    mailboxes = [] if case.is_mail else outgoing_mail.senders()
    return render(
        request,
        "web/support_case.html",
        {
            "nav": "support",
            "case": case,
            "form": form,
            "ask_form": SupportAskForm(),
            "answer_mail_form": SupportAnswerMailForm(
                mailboxes=mailboxes, initial={"subject": case.title}
            ),
            "has_mailboxes": bool(mailboxes),
            "conversation": list(case.messages.all()),
            "files": support.files(case),
            "matter": (
                matter_service.get(
                    int(case.matter_urn.removeprefix("jeeves:matter:")), request.user
                )
                if case.matter_urn.removeprefix("jeeves:matter:").isdigit()
                else None
            ),
            "costs": support.costs(case),
            "research_task": support.research_task(case),
            "research_ready": bool(case.code_question.strip()) and "github_repo" not in missing,
            "issue_proposal": support.issue_proposal(case),
            "answer_proposal": support.answer_proposal(case),
            "missing_rule": missing,
            "rule_add_url": _support_rule_url(case) if missing else "",
            "error_text": SUPPORT_ERRORS.get(case.error_type, case.error_type),
            "research_error_text": SUPPORT_ERRORS.get(case.research_error, case.research_error),
            "source_link": _source_link(case.source_urn),
            "agira": support_agira.progress(case),
            "issue_target": issue_target,
            "github": support.github_progress(case),
            "agira_link_form": SupportAgiraLinkForm(),
            "agira_error_text": SUPPORT_AGIRA_ERRORS.get(case.agira_error, case.agira_error),
        },
    )


def _source_link(source_urn: str) -> str:
    """Link to the source's own page (ADR 0056)."""
    try:
        return reverse("web:source", args=[source_urn])
    except NoReverseMatch:  # an URN the route does not accept gets no link
        return ""


@login_required
@require_POST
def support_ask(request, pk: int):
    """A follow-up question on the case (ADR 0078)."""
    case = get_object_or_404(SupportCase, pk=pk, on_behalf_of=request.user)
    form = SupportAskForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Die Rückfrage ist leer oder zu lang."))
    else:
        try:
            support.ask(case, form.cleaned_data["text"], by_user=request.user)
        except orchestration.OfferError as exc:
            _support_problem(request, exc)
        else:
            messages.success(request, _("Sehr wohl, ich sehe es mir an."))
    return redirect(reverse("web:support_case", args=[case.pk]) + "#gespraech")


@login_required
@require_POST
def support_answer_mail(request, pk: int):
    """The answer of a case without a mail as a new mail, sent after approval (ADR 0074)."""
    case = get_object_or_404(SupportCase, pk=pk, on_behalf_of=request.user)
    form = SupportAnswerMailForm(request.POST, mailboxes=outgoing_mail.senders())
    if not form.is_valid():
        messages.error(request, _("Bitte Postfach, Empfänger und Betreff angeben."))
        return redirect("web:support_case", pk=case.pk)
    try:
        proposal = support.propose_answer_mail(
            case,
            by_user=request.user,
            to=form.cleaned_data["to"],
            subject=form.cleaned_data["subject"],
            sender=form.cleaned_data["sender"],
        )
    except orchestration.OfferError as exc:
        _support_problem(request, exc)
        return redirect("web:support_case", pk=case.pk)
    messages.success(request, _("Die Antwort liegt zur Freigabe im Eingang."))
    return redirect("web:proposal", pk=proposal.pk)


SUPPORT_ACTIONS = {
    "agira-abfragen": support_agira.refresh,
    "agira-loesen": support_agira.unlink,
    "recherche": support.start_research,
    "issue": support.propose_issue,
    "antwort": support.propose_answer,
    "uebernehmen": support.take_research_into_issue,
    "neu": support.reanalyse,
    "abschliessen": support.close,
}


SUPPORT_DONE = {
    "agira-abfragen": gettext_lazy("Ich frage den Stand in Agira ab. Gleich neu laden."),
    "agira-loesen": gettext_lazy("Die Verknüpfung ist gelöst. In Agira ändert sich nichts."),
    "recherche": gettext_lazy(
        "Sehr wohl, ich sehe mir den Code an (nur lesend). Das dauert einige Minuten."
    ),
    "issue": gettext_lazy("Das Issue liegt zur Freigabe im Eingang."),
    "antwort": gettext_lazy("Der Antwortentwurf liegt zur Freigabe im Eingang."),
    "uebernehmen": gettext_lazy("Das Ergebnis steht jetzt im Issue-Entwurf."),
    "neu": gettext_lazy("Ich arbeite den Fall neu aus. Deine Änderungen bleiben."),
    "abschliessen": gettext_lazy("Fall abgeschlossen."),
}


@login_required
@require_POST
def support_agira_link(request, pk: int):
    """Link the case with an Agira issue that exists already (ADR 0097)."""
    case = get_object_or_404(SupportCase, pk=pk, on_behalf_of=request.user)
    form = SupportAgiraLinkForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Die Agira-Nummer ist ungültig."))
    else:
        try:
            support_agira.link(case, form.cleaned_data["item"], by_user=request.user)
        except orchestration.OfferError as exc:
            _support_problem(request, exc)
        else:
            messages.success(request, _("Verknüpft. Ich lese den Stand aus Agira."))
    return redirect("web:support_case", pk=case.pk)


SUPPORT_AGIRA_ERRORS = {
    "not_found": gettext_lazy("Agira kennt dieses Issue nicht oder hat die Abfrage abgelehnt."),
    "unreadable": gettext_lazy("Agiras Antwort war nicht lesbar."),
    "timeout": gettext_lazy("Agira hat nicht rechtzeitig geantwortet."),
}


@login_required
@require_POST
def support_action(request, pk: int, action: str):
    case = get_object_or_404(SupportCase, pk=pk, on_behalf_of=request.user)
    if action not in SUPPORT_ACTIONS:
        raise Http404
    try:
        outcome = SUPPORT_ACTIONS[action](case, by_user=request.user)
    except orchestration.OfferError as exc:
        _support_problem(request, exc)
        return redirect("web:support_case", pk=case.pk)
    messages.success(request, SUPPORT_DONE[action])
    if isinstance(outcome, Proposal):
        return redirect("web:proposal", pk=outcome.pk)
    return redirect("web:support_case", pk=case.pk)
