"""The person's decisions on Jeeves development proposals."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from jeeves.connections.models import Connection
from jeeves.orchestration import (
    improvement_agents,
    improvement_issues,
    improvement_tracking,
    improvements,
)
from jeeves.orchestration.models import ImprovementProposal, ImprovementVerificationPlan


class ReviewForm(forms.Form):
    revision = forms.IntegerField(min_value=1, max_value=2**31 - 1, widget=forms.HiddenInput)
    action = forms.ChoiceField(choices=[(key, key) for key in (*improvements.ACTIONS, "reopen")])
    title = forms.CharField(
        max_length=improvements.TITLE_LIMIT, required=False, label=gettext_lazy("Titel")
    )
    brief = forms.CharField(
        max_length=improvements.BRIEF_LIMIT,
        required=False,
        label=gettext_lazy("Gewünschtes Ergebnis"),
        widget=forms.Textarea(attrs={"rows": 4}),
    )


class PlanForm(forms.Form):
    revision = forms.IntegerField(min_value=0, max_value=2**31 - 1, widget=forms.HiddenInput)
    expected_outcome = forms.CharField(
        max_length=improvements.PLAN_FIELDS["expected_outcome"],
        label=gettext_lazy("Erwartetes Ergebnis"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    verification_check = forms.CharField(
        max_length=improvements.PLAN_FIELDS["verification_check"],
        label=gettext_lazy("Konkrete Prüfung"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    baseline = forms.CharField(
        max_length=improvements.PLAN_FIELDS["baseline"],
        label=gettext_lazy("Ausgangswert"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    observation_window = forms.CharField(
        max_length=improvements.PLAN_FIELDS["observation_window"],
        label=gettext_lazy("Beobachtungszeitraum"),
        help_text=gettext_lazy("Etwa 14 Tage nach der Bereitstellung"),
    )


def _initial(proposal):
    return {"revision": proposal.revision, "title": proposal.title, "brief": proposal.brief}


@login_required
@require_safe
def index(request):
    qs = improvements.list_for(request.user)
    selected = request.GET.get("status", "")
    if selected in ImprovementProposal.Status.values:
        qs = qs.filter(status=selected)
    return render(
        request,
        "web/improvements.html",
        {
            "nav": "improvements",
            "page": Paginator(qs, 30).get_page(request.GET.get("seite")),
            "selected": selected,
            "statuses": ImprovementProposal.Status.choices,
        },
    )


@login_required
@require_POST
def prepare(request, pk):
    try:
        proposal = improvements.prepare(pk, user=request.user)
    except improvements.ReviewError as exc:
        if str(exc) == "unknown":
            raise Http404 from exc
        messages.error(request, _("Für einen Vorschlag fehlt ein bestätigter Befund."))
        return redirect("web:capability_gap", pk=pk)
    return redirect("web:improvement", pk=proposal.pk)


@login_required
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    proposal = get_object_or_404(
        improvements.list_for(request.user).select_related("assessment"), pk=pk
    )
    form = ReviewForm(initial=_initial(proposal))
    if request.method == "POST":
        form = ReviewForm(request.POST, initial=_initial(proposal))
        if form.is_valid():
            data = form.cleaned_data
            try:
                improvements.review(
                    pk,
                    user=request.user,
                    expected_revision=data["revision"],
                    action=data["action"],
                    title=data["title"],
                    brief=data["brief"],
                )
            except improvements.ReviewError as exc:
                if str(exc) == "missing_brief":
                    form.add_error("brief", _("Beschreibe zuerst das gewünschte Ergebnis."))
                elif str(exc) == "invalid":
                    form.add_error("title", _("Gib einen Titel ein."))
                elif str(exc) == "issue_active":
                    messages.error(request, _("Die GitHub-Übergabe muss zuerst geklärt werden."))
                    return redirect("web:improvement", pk=pk)
                else:
                    messages.error(
                        request, _("Der Vorschlag hat sich geändert. Prüfe den neuen Stand.")
                    )
                    return redirect("web:improvement", pk=pk)
            else:
                return redirect("web:improvement", pk=pk)
    return _render(request, proposal, form, _plan_form(proposal))


def _plan_initial(proposal):
    plan = ImprovementVerificationPlan.objects.filter(improvement=proposal).first()
    if plan is None:
        return {"revision": 0}
    return {
        "revision": plan.revision,
        **{name: getattr(plan, name) for name in improvements.PLAN_FIELDS},
    }


def _plan_form(proposal, data=None):
    return PlanForm(data, initial=_plan_initial(proposal), prefix="plan")


@login_required
@require_POST
def save_plan(request, pk):
    proposal = get_object_or_404(
        improvements.list_for(request.user).select_related("assessment"), pk=pk
    )
    plan_form = _plan_form(proposal, request.POST)
    if plan_form.is_valid():
        data = plan_form.cleaned_data
        try:
            improvements.save_verification_plan(
                pk,
                user=request.user,
                expected_revision=data["revision"],
                **{name: data[name] for name in improvements.PLAN_FIELDS},
            )
        except improvements.ReviewError as exc:
            if str(exc) == "unknown":
                raise Http404 from exc
            if str(exc) == "invalid":
                plan_form.add_error(None, _("Prüfe die Angaben zum Prüfplan."))
            else:
                messages.error(
                    request,
                    _("Der Prüfplan hat sich geändert. Prüfe die zuletzt gespeicherten Werte."),
                )
                return redirect("web:improvement", pk=pk)
        else:
            messages.success(request, _("Der Prüfplan wurde gespeichert."))
            return redirect("web:improvement", pk=pk)
    return _render(request, proposal, ReviewForm(initial=_initial(proposal)), plan_form)


def _render(request, proposal, form, plan_form):
    basis = improvements.evidence_basis(proposal)
    issue = improvement_issues.state(proposal)
    return render(
        request,
        "web/improvement.html",
        {
            "nav": "improvements",
            "proposal": proposal,
            "form": form,
            "plan_form": plan_form,
            "reviewable": proposal.status in ImprovementProposal.REVIEWABLE,
            "can_reopen": issue["status"] not in improvement_issues.BLOCKING,
            "issue": issue,
            "tracking": improvement_tracking.overview(proposal) if issue["issue"] else None,
            "agents": improvement_agents.overview(proposal) if issue["issue"] else None,
            "issue_repo": improvement_issues.destination(),
            "issue_approved": proposal.status == ImprovementProposal.Status.APPROVED,
            **basis,
        },
        status=400 if form.errors or plan_form.errors else 200,
    )


_SETUP_MISSING = {
    Connection.Kind.GITHUB_ISSUES: gettext_lazy(
        "Für %(repo)s fehlt eine GitHub-Schreibverbindung. Lege sie unter Verbindungen an: "
        "Art „%(kind)s“, als Geheimnis ein fine-grained Token von %(owner)s nur mit „Issues: Read "
        'and write“, Konfiguration {"owners": ["%(owner)s"]}. Danach Werkzeuge abgleichen und '
        "%(tool)s als schreibend einstufen. Derselbe Token darf auch in der Verbindung "
        "„GitHub-Agent auslösen“ stehen, wenn er beide Rechte hat."
    ),
    Connection.Kind.GITHUB_ACTIONS: gettext_lazy(
        "Für %(repo)s fehlt eine Verbindung der Art „%(kind)s“. Lege sie unter Verbindungen an: "
        "als Geheimnis ein fine-grained Token nur für dieses Repository mit „Actions: Read and "
        'write“, Konfiguration {"repo": "%(repo)s"}. Danach Werkzeuge abgleichen und %(tool)s '
        "als schreibend einstufen."
    ),
}


def _setup_hint(connection, problem, *, kind, tool):
    """Say exactly what the write connection still lacks and link to where it is set up."""
    repo = improvement_issues.destination()
    values = {
        "repo": repo,
        "owner": repo.split("/", 1)[0],
        "kind": Connection.Kind(kind).label,
        "tool": tool,
        "slug": connection.slug if connection else "",
    }
    if problem == "secret":
        text = _("Die Verbindung „%(slug)s“ hat noch kein Token. Trag es dort ein.") % values
    elif problem == "tool":
        text = (
            _(
                "Das Werkzeug %(tool)s der Verbindung „%(slug)s“ ist noch nicht als schreibend "
                "eingestuft. Gleiche dort die Werkzeuge ab und stufe es ein."
            )
            % values
        )
    else:
        text = _SETUP_MISSING[kind] % values
    return format_html(
        '{} <a href="{}">{}</a>', text, reverse("web:connections"), _("Zu den Verbindungen")
    )


def _error(exc, errors, module, kind):
    if str(exc) != "connection":
        return errors[str(exc)]
    connection, problem = module.setup_state(improvement_issues.destination())
    return _setup_hint(connection, problem, kind=kind, tool=module.TOOL)


@login_required
@require_POST
def prepare_issue(request, pk):
    raw = request.POST.get("revision", "")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        return redirect("web:improvement", pk=pk)
    try:
        approval = improvement_issues.prepare(pk, user=request.user, expected_revision=int(raw))
    except improvement_issues.HandoffError as exc:
        if str(exc) == "unknown":
            raise Http404 from exc
        errors = {
            "repo": _(
                "Für die Weiterentwicklung ist kein gültiges GitHub-Repository eingerichtet."
            ),
            "blocked": _("Prüfe zuerst die bisherige GitHub-Übergabe."),
            "stale": _("Prüfe den aktuellen Stand des Verbesserungsvorschlags."),
        }
        messages.error(
            request, _error(exc, errors, improvement_issues, Connection.Kind.GITHUB_ISSUES)
        )
        return redirect("web:improvement", pk=pk)
    return redirect("web:proposal", pk=approval.pk)


@login_required
@require_POST
def prepare_agent(request, pk):
    """Prepare the approval of one agent stage; it is sent only after the approval (ADR 0135)."""
    raw, pull = request.POST.get("revision", ""), request.POST.get("pull", "0")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        return redirect("web:improvement", pk=pk)
    if not pull.isascii() or not pull.isdecimal() or len(pull) > 10:
        return redirect("web:improvement", pk=pk)
    try:
        approval = improvement_agents.prepare(
            pk,
            user=request.user,
            role=request.POST.get("role", ""),
            expected_revision=int(raw),
            pull=int(pull),
        )
    except improvement_agents.AgentError as exc:
        if str(exc) == "unknown":
            raise Http404 from exc
        errors = {
            "role": _("Diese Agentenrolle gibt es nicht."),
            "stale": _("Prüfe den aktuellen Stand des Verbesserungsvorschlags."),
            "unpublished": _("Der Vorschlag hat noch kein GitHub-Issue."),
            "repo": _("Das Issue liegt nicht im eingerichteten Weiterentwicklungs-Repository."),
            "pull": _("Für ein Review braucht es einen zugeordneten, offenen Pull Request."),
            "blocked": _("Diese Stufe wurde schon ausgelöst oder muss zuerst geklärt werden."),
        }
        messages.error(
            request, _error(exc, errors, improvement_agents, Connection.Kind.GITHUB_ACTIONS)
        )
        return redirect("web:improvement", pk=pk)
    return redirect("web:proposal", pk=approval.pk)


@login_required
@require_POST
def link_pull(request, pk):
    proposal = get_object_or_404(improvements.list_for(request.user), pk=pk)
    try:
        improvement_tracking.link_pull(proposal, request.POST.get("pull", ""), user=request.user)
    except improvement_tracking.TrackingError as exc:
        errors = {
            "invalid_pull": _(
                "Gib eine PR-Nummer oder einen GitHub-PR-Link aus demselben Repository ein."
            ),
            "unpublished": _("Der Vorschlag hat noch kein GitHub-Issue."),
            "pull_limit": _("Entferne eine alte PR-Zuordnung, bevor du eine neue hinzufügst."),
        }
        messages.error(request, errors[str(exc)])
    return redirect("web:improvement", pk=pk)


@login_required
@require_POST
def unlink_pull(request, pk, number):
    proposal = get_object_or_404(improvements.list_for(request.user), pk=pk)
    if 0 < number <= 2**31 - 1:
        improvement_tracking.unlink_pull(proposal, number, user=request.user)
    return redirect("web:improvement", pk=pk)
