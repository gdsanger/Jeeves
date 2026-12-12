"""App views. No business logic here: every change goes through a service."""

from __future__ import annotations

import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST
from django_q.tasks import async_task

from jeeves.ai.gateway import month_to_date_eur
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections.models import Tool
from jeeves.rules.models import Rule
from jeeves.skills.definition import all_skill_folders, lint
from jeeves.skills.models import SkillRun
from jeeves.storage import service as storage
from jeeves.storage.models import Upload

from .forms import UploadForm

PROBLEM_MESSAGES = {
    "stale": gettext_lazy("Der Vorschlag hat sich inzwischen geändert. Bitte noch einmal ansehen."),
    "expired": gettext_lazy("Der Vorschlag ist abgelaufen."),
    "not_pending": gettext_lazy("Der Vorschlag ist nicht mehr offen."),
    "not_open": gettext_lazy("Der Vorschlag ist nicht mehr offen."),
}


def _greeting() -> str:
    hour = timezone.localtime().hour
    if hour < 11:
        return _("Guten Morgen")
    if hour < 18:
        return _("Guten Tag")
    return _("Guten Abend")


def _own_proposals(request):
    return Proposal.objects.filter(on_behalf_of=request.user)


@login_required
def home(request):
    open_qs = _own_proposals(request).filter(status__in=Proposal.OPEN)
    return render(
        request,
        "web/home.html",
        {
            "nav": "home",
            "greeting": _greeting(),
            "open_count": open_qs.count(),
            "open_proposals": open_qs[:5],
            "runs": SkillRun.objects.filter(on_behalf_of=request.user)[:6],
            "month_cost": month_to_date_eur(),
            "budget": settings.JEEVES_AI_MONTHLY_BUDGET_EUR,
            "upload_form": UploadForm(),
        },
    )


@login_required
def inbox(request):
    own = _own_proposals(request)
    return render(
        request,
        "web/inbox.html",
        {
            "nav": "inbox",
            "open_proposals": own.filter(status__in=Proposal.OPEN),
            "recent": own.exclude(status__in=Proposal.OPEN)[:20],
        },
    )


@login_required
def proposal_detail(request, pk: int):
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    executions = {e.index: e for e in proposal.executions.all()}
    actions = [
        {
            **action,
            "arguments_json": json.dumps(action.get("arguments", {}), ensure_ascii=False, indent=2),
            "execution": executions.get(index),
        }
        for index, action in enumerate(proposal.actions)
    ]
    run = None
    if proposal.run_urn.startswith("jeeves:run:"):
        run = SkillRun.objects.filter(pk=proposal.run_urn.rsplit(":", 1)[-1]).first()
    return render(
        request,
        "web/proposal.html",
        {
            "nav": "inbox",
            "proposal": proposal,
            "actions": actions,
            "open_states": list(Proposal.OPEN),
            "run": run,
            "run_result": json.dumps(run.result, ensure_ascii=False, indent=2) if run else "",
        },
    )


def _report(request, exc: approvals.ProposalError) -> None:
    messages.error(request, PROBLEM_MESSAGES.get(exc.reason, str(exc)))


@login_required
@require_POST
def proposal_approve(request, pk: int):
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        proposal = approvals.approve(
            proposal,
            by_user=request.user,
            expected_fingerprint=request.POST.get("fingerprint", ""),
            note=request.POST.get("note", "")[:2000],
        )
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        if proposal.status == Proposal.Status.EXECUTED:
            messages.success(request, _("Freigegeben und ausgeführt."))
        else:
            messages.error(request, _("Freigegeben, aber eine Aktion ist fehlgeschlagen."))
    return redirect("web:proposal", pk=pk)


@login_required
@require_POST
def proposal_reject(request, pk: int):
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        approvals.reject(proposal, by_user=request.user, note=request.POST.get("note", "")[:2000])
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        messages.success(request, _("Erledigt."))
    return redirect("web:inbox")


@login_required
@require_POST
def proposal_correct(request, pk: int):
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        index = int(request.POST.get("action_index", ""))
        arguments = json.loads(request.POST.get("arguments", ""))
        if not isinstance(arguments, dict) or not 0 <= index < len(proposal.actions):
            raise ValueError
    except ValueError:
        messages.error(request, _("Die Korrektur ist kein gültiges JSON-Objekt."))
        return redirect("web:proposal", pk=pk)
    try:
        approvals.correct(proposal, by_user=request.user, action_index=index, arguments=arguments)
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        messages.success(request, _("Korrektur gespeichert. Bitte jetzt freigeben."))
    return redirect("web:proposal", pk=pk)


@login_required
def studio(request):
    skills = []
    for folder in all_skill_folders():

        def read(name, folder=folder):
            path = folder / name
            return path.read_text(encoding="utf-8") if path.is_file() else ""

        skills.append(
            {
                "name": folder.name,
                "problems": lint(folder),
                "skill_md": read("SKILL.md"),
                "jeeves_yaml": read("jeeves.yaml"),
            }
        )
    tools = Tool.objects.select_related("connection")
    return render(
        request,
        "web/studio.html",
        {
            "nav": "studio",
            "skills": skills,
            "rules": Rule.objects.all(),
            "tools": tools,
            "unclassified": tools.filter(classification=Tool.Classification.UNCLASSIFIED).count(),
        },
    )


@login_required
@require_POST
def upload(request):
    form = UploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("web:home")
    try:
        stored, created = storage.store(form.cleaned_data["file"], uploaded_by=request.user)
    except storage.UploadRejected as exc:
        messages.error(
            request,
            {
                "too_large": _("Die Datei ist zu groß."),
                "empty": _("Die Datei ist leer."),
            }.get(exc.reason, str(exc)),
        )
        return redirect("web:home")
    skill = form.cleaned_data.get("skill")
    if skill:
        inputs = {
            "instruction": form.cleaned_data["instruction"],
            "upload_urn": str(stored.urn),
            "filename": stored.original_name,
            "content_type": stored.content_type,
        }
        async_task(
            "jeeves.skills.tasks.run_skill_task",
            skill,
            inputs,
            request.user.pk,
            str(stored.urn),
            timeout=settings.LLM_TASK_TIMEOUT_MAX,
        )
        messages.success(request, _("Datei abgelegt, %(skill)s läuft.") % {"skill": skill})
    elif created:
        messages.success(request, _("Datei abgelegt."))
    else:
        messages.success(request, _("Diese Datei war schon da."))
    return redirect("web:home")


@login_required
def download(request, pk: int):
    upload = get_object_or_404(Upload, pk=pk, uploaded_by=request.user)
    try:
        handle = upload.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    response = FileResponse(
        handle, as_attachment=True, filename=upload.original_name, content_type=upload.content_type
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response
