"""App views. No business logic here: every change goes through a service."""

from __future__ import annotations

import json
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.agents.definition import all_agent_folders
from jeeves.agents.definition import lint as lint_agent
from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections import catalogue, oauth, webpush
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import sync_connection_tools
from jeeves.context import service as context
from jeeves.context.models import Source, SyncState
from jeeves.memory import service as memory
from jeeves.memory.models import Experience, Fact
from jeeves.orchestration import (
    ai_budget,
    archive,
    casework,
    dashboard,
    health,
    kigis_drafts,
    notices,
    office,
    outgoing_mail,
    reclassify,
    sentry,
    skill_authoring,
    sources,
    todos,
)
from jeeves.orchestration import autonomy as autonomy_degree
from jeeves.orchestration import briefing as morning
from jeeves.orchestration import house as home_assistant
from jeeves.orchestration import info as info_mails
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration import push as push_service
from jeeves.orchestration import search as global_search
from jeeves.orchestration import service as orchestration
from jeeves.orchestration import unclear as unclear_proposals
from jeeves.orchestration import uploads as upload_hand_on
from jeeves.orchestration.models import (
    Autonomy,
    Briefing,
    Notice,
    PushSubscription,
    SkillChat,
    Suggestion,
    SupportCase,
    Task,
    Todo,
)
from jeeves.rules.models import Rule
from jeeves.skills import drafts as skill_drafts
from jeeves.skills.definition import (
    SkillInvalid,
    all_skill_folders,
    is_disabled,
    lint,
    skill_folder,
)
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillDraft, SkillRun
from jeeves.storage import service as storage
from jeeves.storage.models import Upload

from ..forms import (
    KIND_LABELS,
    CaseBriefForm,
    ForwardForm,
    HintForm,
    LetterForm,
    ProfileForm,
    PushSettingsForm,
    ReminderForm,
    SkillChatForm,
    SourceContextsForm,
    SourceMailForm,
    SourceSearchForm,
    StructureForm,
    TodoCaptureForm,
    TodoCaseForm,
    TodoForm,
    ToolClassifyForm,
    UploadForm,
)
from .common import TODO_PROBLEMS, _offer_problem, _own_proposals, _report
from .matters import _item_href, matter_panel
from .support import _support_problem

SYNC_HINTS = {
    "HTTP 401": gettext_lazy("Der Server lehnt die Anmeldung ab: Token oder Header prüfen."),
    "HTTP 403": gettext_lazy("Der Server lehnt die Anmeldung ab: Token oder Header prüfen."),
    "HTTP 404": gettext_lazy("Unter dieser URL gibt es keinen MCP-Endpunkt: Pfad prüfen."),
    "HTTP 405": gettext_lazy("Der Endpunkt spricht kein Streamable HTTP: URL prüfen (nicht /sse)."),
    "HTTP 421": gettext_lazy(
        "Der MCP-Server kennt den Hostnamen nicht: auf dem Server die erlaubten Hosts setzen."
    ),
    "ConnectError": gettext_lazy("Der Server ist nicht erreichbar: Adresse und Netz prüfen."),
    "HTTP error": gettext_lazy(
        "Der Server antwortet mit einem HTTP-Fehler: Log des MCP-Servers prüfen."
    ),
}


def _greeting() -> str:
    hour = timezone.localtime().hour
    if hour < 11:
        return _("Guten Morgen")
    if hour < 18:
        return _("Guten Tag")
    return _("Guten Abend")


@login_required
def home(request):
    open_qs = _own_proposals(request).filter(status__in=Proposal.OPEN)
    suggestions = orchestration.offered_suggestions(request.user)
    return render(
        request,
        "web/home.html",
        {
            "nav": "home",
            "greeting": _greeting(),
            "core": dashboard.core(request.user),
            "autonomy": autonomy_degree.overview(request.user),
            **_needs(request),
            "now": _now_item(suggestions, open_qs),
            "running": dashboard.running(request.user),
            "kigis": dashboard.kigis(request.user),
            "agira": dashboard.agira(request.user),
            "agenda": dashboard.agenda(request.user),
            "briefing": morning.today_for(request.user),
            "info": info_mails.board(request.user),
            "matters_board": _matters_board(request.user),
            "systems": dashboard.systems(),
            "quick_actions": orchestration.quick_actions(),
            "assist": _assist(request.user, suggestions),
            "upload_form": UploadForm(),
            "case_form": CaseBriefForm(auto_id="case_%s"),
            "todo_form": TodoCaptureForm(),
            "todo_count": todos.open_count(request.user),
        },
    )


def _assist(user, suggestions=None) -> dict:
    """What the dock offers for uploaded files (ADR 0094): while Jeeves reads and ranks a file
    it says so (and the partial polls); then the ranked skills, the matters the file may belong
    to and "Nur ablegen"."""
    if suggestions is None:
        suggestions = orchestration.offered_suggestions(user)
    offers = orchestration.open_upload_offers(user)
    reading = orchestration.uploads_being_read(user)
    shown = {o.source_urn for o in offers if o.source_urn not in reading}
    matter_offers = [
        {"item": item, "percent": matter_service.percent(item)}
        for item in matter_service.upload_suggestions(shown)[:MATTERS_IN_DOCK]
    ]
    first = next((o for o in offers if o.source_urn in shown), None)
    return {
        "reading": list(reading.values()),
        "suggestions": suggestions,
        "matters": matter_offers,
        "dismiss": first,
        "filename": first.inputs.get("filename", "") if first else "",
    }


@login_required
def live_assist(request):
    return render(request, "web/_assist.html", {"assist": _assist(request.user)})


def _needs(request) -> dict:
    """What the "Braucht dich" card shows: open proposals and open notices."""
    open_qs = _own_proposals(request).filter(status__in=Proposal.OPEN)
    proposal_count = open_qs.count()
    notice_count = notices.open_notices(request.user).count()
    return {
        "open_count": proposal_count + notice_count,
        "proposal_count": proposal_count,
        "open_proposals": list(open_qs[:4]),
        "notice_count": notice_count,
        "open_notices": list(notices.open_notices(request.user)[:6]),
    }


@login_required
def live_needs(request):
    return render(request, "web/_needs.html", _needs(request))


def _now_item(suggestions, open_qs):
    """The one next sensible step: the best suggestion, else the oldest open proposal."""
    if suggestions:
        return {"suggestion": suggestions[0]}
    oldest = open_qs.order_by("created_at").first()
    return {"proposal": oldest} if oldest else None


@login_required
def live_core(request):
    return render(request, "web/_core.html", {"core": dashboard.core(request.user)})


@login_required
def live_autonomy(request):
    return render(
        request, "web/_autonomy.html", {"autonomy": autonomy_degree.overview(request.user)}
    )


@login_required
def live_kigis(request):
    return render(request, "web/_kigis.html", {"kigis": dashboard.kigis(request.user)})


@login_required
def live_agira(request):
    return render(request, "web/_agira.html", {"agira": dashboard.agira(request.user)})


@login_required
def live_agenda(request):
    return render(request, "web/_agenda.html", {"agenda": dashboard.agenda(request.user)})


# Morning briefing (ADR 0080)


@login_required
def briefing_page(request, pk: int | None = None):
    own = Briefing.objects.filter(on_behalf_of=request.user)
    briefing = get_object_or_404(own, pk=pk) if pk else morning.today_for(request.user)
    if briefing is not None:
        morning.mark_read(briefing)
    return render(
        request,
        "web/briefing.html",
        {
            "nav": "home",
            "briefing": briefing,
            "today": briefing is not None and briefing.day == timezone.localdate(),
            "recent": list(own.exclude(pk=briefing.pk if briefing else None)[:10]),
            "mail_configured": bool(settings.JEEVES_BRIEFING_MAILBOX),
        },
    )


@login_required
@require_POST
def briefing_refresh(request):
    morning.create(request.user, refresh=True)
    messages.success(request, _("Briefing neu zusammengestellt."))
    return redirect("web:briefing")


@login_required
@require_POST
def briefing_read(request, pk: int):
    briefing = get_object_or_404(Briefing, pk=pk, on_behalf_of=request.user)
    morning.mark_read(briefing)
    return redirect("web:home")


@login_required
def live_info(request):
    return render(request, "web/_info.html", {"info": info_mails.board(request.user)})


def _matters_board(user) -> dict:
    """The dashboard card "Vorgänge" (ADR 0076): suggestions to decide, mails attached by thread."""
    board = matter_service.board(user)
    for row in board["suggested"] + board["attached"]:
        row["href"] = _item_href(row)
    return board


@login_required
def live_matters(request):
    return render(request, "web/_matters_board.html", {"board": _matters_board(request.user)})


@login_required
def live_running(request):
    return render(request, "web/_running.html", {"running": dashboard.running(request.user)})


@login_required
def inbox(request):
    own = _own_proposals(request)
    return render(
        request,
        "web/inbox.html",
        {
            "nav": "inbox",
            "open_proposals": own.filter(status__in=Proposal.OPEN),
            "open_notices": notices.open_notices(request.user),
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
            "mail_body": approvals.mail_body_html(action),
            "can_attach": approvals.can_attach(action),
            "attachments": approvals.mail_attachments(action),
        }
        for index, action in enumerate(proposal.actions)
    ]
    run = None
    step_proposals = []
    if proposal.run_urn.startswith("jeeves:run:"):
        run = SkillRun.objects.filter(pk=proposal.run_urn.rsplit(":", 1)[-1]).first()
    elif proposal.run_urn.startswith("jeeves:agentrun:"):
        agent_run = AgentRun.objects.filter(pk=proposal.run_urn.rsplit(":", 1)[-1]).first()
        if agent_run is not None:
            step_proposals = list(agent_run.step_proposals().filter(on_behalf_of=request.user))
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
            "step_proposals": step_proposals,
            "has_mail_editor": proposal.status == Proposal.Status.PENDING
            and any(a["mail_body"] for a in actions),
            "can_repropose": approvals.can_repropose(proposal),
            "limits_reached": approvals.limits_reached(proposal),
            "retried_by": Proposal.objects.filter(retry_of=proposal).first(),
            "sentry_issue": sentry.short_id_of(proposal),
            "sentry_notice": sentry.notice_of(proposal),
            "sentry_take_over": sentry.can_take_over(proposal),
            "sentry_research": sentry.research_offered(),
            "sentry_resolve": sentry.resolve_offered(),
            "kigis_send": kigis_drafts.send_view(proposal),
            "chat_mail": outgoing_mail.send_view(proposal),
            "hand_on": upload_hand_on.alternatives(proposal),
            "reclassify_options": reclassify.options(proposal),
            "reclassify_fact": reclassify.suggested_fact(proposal),
            "reclassify_done": reclassify.corrections(proposal),
            "support_case": SupportCase.objects.filter(
                pk=proposal.run_urn.removeprefix("jeeves:support:"), on_behalf_of=request.user
            ).first()
            if proposal.run_urn.startswith("jeeves:support:")
            and proposal.run_urn.removeprefix("jeeves:support:").isdigit()
            else None,
            "case_file": casework.case_file(casework.case_file_run(proposal)),
            **_missing_rule(proposal),
            **_unclear_context(request, proposal),
        },
    )


def _unclear_context(request, proposal) -> dict:
    """ "Wie weiter?" for an unclear proposal (ADR 0075): built from what it is about."""
    if not unclear_proposals.is_open(proposal):
        return {}
    subject = unclear_proposals.subject_of(proposal)
    source = subject.source if subject is not None else None
    usable = source is not None and source.status != Source.Status.REMOVED
    return {
        "unclear": True,
        "unclear_subject": subject,
        "unclear_source": source if usable else None,
        "unclear_offers": usable and "offers" in sources.options(source),
        "unclear_support": usable and source.kind in ("mail", "upload"),
        "unclear_todo_text": unclear_proposals.todo_text(proposal),
        "unclear_retry": unclear_proposals.retry_plan(proposal),
        "unclear_matter_panel": matter_panel(request, subject.urn) if usable else None,
        "case_offered": casework.offered(proposal),
    }


@login_required
@require_POST
def proposal_unclear_todo(request, pk: int):
    """Unclear proposal → todo; the proposal closes as "Erledigt" (ADR 0075)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        todo = unclear_proposals.to_todo(
            proposal, request.POST.get("text", ""), by_user=request.user
        )
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(
        request,
        _("Aufgabe angelegt: %(title)s. Ich qualifiziere sie gleich.") % {"title": todo.title},
    )
    return redirect("web:todo", pk=todo.pk)


@login_required
@require_POST
def proposal_unclear_retry(request, pk: int):
    """Run the unclear proposal's skill or agent again, with the person's hint (ADR 0075)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        unclear_proposals.retry(proposal, hint=request.POST.get("hint", ""), by_user=request.user)
    except orchestration.OfferError as exc:
        if exc.reason == "already_running":
            messages.error(request, _("Das läuft schon. Einen Moment bitte."))
        else:
            _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(
        request,
        _("Sehr wohl, ich versuche es noch einmal. Der neue Vorschlag kommt in den Eingang."),
    )
    return redirect("web:inbox")


@login_required
@require_POST
def proposal_case_work(request, pk: int):
    """Hand an unclear proposal to the case worker, who works it to a solution (ADR 0101)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        casework.start(proposal, hint=request.POST.get("hint", ""), by_user=request.user)
    except orchestration.OfferError as exc:
        if exc.reason == "already_running":
            messages.error(request, _("Der Fallbearbeiter arbeitet schon daran."))
        else:
            _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(
        request,
        _(
            "Sehr wohl, der Fallbearbeiter übernimmt. Was er herausfindet, steht hier in der "
            "Fallakte; alles mit Außenwirkung kommt zur Freigabe."
        ),
    )
    return redirect("web:proposal", pk=pk)


def _missing_rule(proposal) -> dict:
    """For a Sentry proposal without a matching rule: a prefilled link to create the rule."""
    project = sentry.missing_rule_project(proposal)
    if not project:
        return {}
    query = urlencode(
        {
            "name": f"Sentry {project} → Agira",
            "skill": sentry.SKILL,
            "conditions": json.dumps(
                [{"field": "input.sentry_project", "op": "eq", "value": project}]
            ),
            "effect": json.dumps({"targets": {"agira_project": 0, "agira_type": 0}}),
        }
    )
    return {
        "missing_rule_project": project,
        "rule_add_url": f"{reverse('admin:jeeves_rules_rule_add')}?{query}",
    }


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
def proposal_discard(request, pk: int):
    """Nothing to do. A Sentry proposal also quiets its notice; any other unclear proposal is
    simply closed as discarded."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    if not sentry.short_id_of(proposal):
        try:
            approvals.discard(
                proposal, by_user=request.user, note=request.POST.get("note", "")[:2000]
            )
        except approvals.ProposalError as exc:
            _report(request, exc)
            return redirect("web:proposal", pk=pk)
        messages.success(request, _("Verworfen: nichts zu tun."))
        return redirect("web:inbox")
    try:
        sentry.discard(proposal, by_user=request.user, note=request.POST.get("note", "")[:1900])
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(request, _("Verworfen: nichts zu tun. Der Sentry-Hinweis ist ruhiggestellt."))
    return redirect("web:inbox")


@login_required
@require_POST
def proposal_reclassify(request, pk: int):
    """Wrongly sorted mail: run another skill on the same mail or attachment (ADR 0060)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    remember = request.POST.get("remember", "") if request.POST.get("learn") else ""
    try:
        outcome = reclassify.reclassify(
            proposal, request.POST.get("option", ""), by_user=request.user, remember=remember
        )
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    message = _("Sehr wohl: %(label)s. Der Vorschlag kommt zur Freigabe in den Eingang.") % {
        "label": outcome.option.label
    }
    if outcome.fact is not None:
        message += " " + _("Für künftig gemerkt.")
    messages.success(request, message)
    return redirect("web:inbox")


@login_required
@require_POST
def proposal_hand_on(request, pk: int):
    """Hand the proposal's upload on to another upload skill (ADR 0052)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        task = upload_hand_on.hand_on(proposal, request.POST.get("skill", ""), by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    label = task.inputs.get("instruction", task.name)
    messages.success(request, _("Sehr wohl: %(label)s.") % {"label": label})
    return redirect("web:inbox")


@login_required
@require_POST
def proposal_reanalyse(request, pk: int):
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        sentry.reanalyse(proposal, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(request, _("Sehr wohl, ich analysiere den Fehler noch einmal."))
    return redirect("web:home")


@login_required
@require_POST
def proposal_take_over(request, pk: int):
    """A Sentry analysis becomes a support case, optionally with code research (ADR 0093)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    research = request.POST.get("research") == "1"
    resolve = request.POST.get("resolve") == "1"
    try:
        outcome = sentry.take_over(
            proposal, by_user=request.user, research=research, resolve=resolve
        )
    except orchestration.OfferError as exc:
        _support_problem(request, exc)
        return redirect("web:proposal", pk=pk)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    if research:
        messages.success(
            request,
            _(
                "Sehr wohl, ich arbeite den Fall aus und sehe mir danach den Code an (nur lesend). "
                "Das dauert einige Minuten."
            ),
        )
    else:
        messages.success(request, _("Sehr wohl, ich arbeite den Fall aus."))
    if outcome.resolved:
        messages.success(request, _("In Sentry als gelöst markiert."))
    elif outcome.resolution is not None:
        messages.error(
            request,
            _("Sentry konnte ich nicht auf gelöst setzen; Details stehen am Vorschlag."),
        )
    return redirect("web:support_case", pk=outcome.case.pk)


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
@require_POST
def proposal_mail_body(request, pk: int):
    """The HTML editor of a mail action (ADR 0073): save the body, or save and approve."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        index = int(request.POST.get("action_index", ""))
    except ValueError:
        index = -1
    try:
        proposal = approvals.correct_mail_body(
            proposal,
            by_user=request.user,
            action_index=index,
            html=request.POST.get("html", ""),
            expected_fingerprint=request.POST.get("fingerprint", ""),
        )
        if "approve" in request.POST:
            proposal = approvals.approve(
                proposal,
                by_user=request.user,
                expected_fingerprint=proposal.fingerprint,
                note=request.POST.get("note", "")[:2000],
            )
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    if "approve" not in request.POST:
        messages.success(request, _("Mailtext gespeichert. Bitte jetzt freigeben."))
    elif proposal.status == Proposal.Status.EXECUTED:
        messages.success(request, _("Freigegeben und ausgeführt."))
    else:
        messages.error(request, _("Freigegeben, aber eine Aktion ist fehlgeschlagen."))
    return redirect("web:proposal", pk=pk)


@login_required
@require_POST
def proposal_files(request, pk: int):
    """Attach files to a pending mail, or remove one, before approving it (ADR 0098)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        index = int(request.POST.get("action_index", ""))
    except ValueError:
        index = -1
    fingerprint = request.POST.get("fingerprint", "")
    remove = request.POST.get("remove", "")
    try:
        if remove.isdigit():
            approvals.detach_file(
                proposal,
                by_user=request.user,
                action_index=index,
                position=int(remove),
                expected_fingerprint=fingerprint,
            )
            messages.success(request, _("Anhang entfernt."))
        else:
            outgoing_mail.attach_uploaded(
                proposal,
                request.FILES.getlist("files"),
                by_user=request.user,
                action_index=index,
                expected_fingerprint=fingerprint,
            )
            messages.success(request, _("Angehängt. Bitte jetzt prüfen und freigeben."))
    except approvals.ProposalError as exc:
        _report(request, exc)
    return redirect("web:proposal", pk=pk)


@login_required
@require_POST
def proposal_repropose(request, pk: int):
    """A refused proposal (e.g. daily write limit) comes back as a new one to approve."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        fresh = approvals.repropose(proposal, by_user=request.user)
    except approvals.ProposalError as exc:
        _report(request, exc)
        return redirect("web:proposal", pk=pk)
    messages.success(request, _("Erneut vorgeschlagen. Bitte prüfen und freigeben."))
    return redirect("web:proposal", pk=fresh.pk)


@login_required
@require_POST
def proposal_kigis_send(request, pk: int):
    """The mail block of a KiGis send proposal: save subject and text, or approve and send."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    subject, text = request.POST.get("betreff", ""), request.POST.get("text", "")
    try:
        if "send" in request.POST:
            proposal = kigis_drafts.approve_and_send(
                proposal,
                by_user=request.user,
                expected_fingerprint=request.POST.get("fingerprint", ""),
                subject=subject,
                text=text,
                note=request.POST.get("note", "")[:2000],
            )
        else:
            kigis_drafts.edit_mail(proposal, by_user=request.user, subject=subject, text=text)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        if "send" not in request.POST:
            messages.success(request, _("Anschreiben gespeichert."))
        elif proposal.status == Proposal.Status.EXECUTED:
            messages.success(
                request, _("Freigegeben: KiGis hat die Rechnung festgeschrieben und gesendet.")
            )
        else:
            messages.error(request, _("Freigegeben, aber der Versand in KiGis ist fehlgeschlagen."))
    return redirect("web:proposal", pk=pk)


def _read(path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


@login_required
def studio(request):
    skills = [
        {
            "name": folder.name,
            "problems": lint(folder),
            "disabled": is_disabled(folder.name),
            "skill_md": _read(folder / "SKILL.md"),
            "jeeves_yaml": _read(folder / "jeeves.yaml"),
        }
        for folder in all_skill_folders()
    ]
    tools = Tool.objects.select_related("connection")
    return render(
        request,
        "web/studio.html",
        {
            "nav": "studio",
            "skills": skills,
            "agents": _agents_raw(),
            "drafts": [
                {
                    "replaces": skill_folder(d.name) is not None,
                    "hints": skill_authoring.draft_hints(d),
                    **_draft_dict(d),
                }
                for d in SkillDraft.objects.filter(status=SkillDraft.Status.DRAFT)
            ],
            "chat_form": SkillChatForm(),
            "chats": skill_authoring.open_chats(request.user)[:20],
            "authoring": bool(skill_authoring.skill_name()),
            "rules": Rule.objects.all(),
            "tools": tools,
            "unclassified": tools.filter(classification=Tool.Classification.UNCLASSIFIED).count(),
        },
    )


def _skill_label(name: str) -> str:
    """A chosen skill without the person's words runs with its label as instruction (ADR 0067)."""
    try:
        return load_skill(name).label or name
    except SkillInvalid:
        return name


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
    orchestration.index_upload(stored)
    orchestration.accept_event(
        source="upload",
        external_id=f"{stored.sha256}:{timezone.now().isoformat()}",
        type="upload.received",
        on_behalf_of=request.user,
        object_urn=str(stored.urn),
        payload={"filename": stored.original_name, "content_type": stored.content_type},
    )
    skill = form.cleaned_data.get("skill")
    instruction = form.cleaned_data.get("instruction", "")
    if skill:
        inputs = {
            "instruction": instruction or _skill_label(skill),
            "upload_urn": str(stored.urn),
            "filename": stored.original_name,
            "content_type": stored.content_type,
        }
        orchestration.submit(
            Task.Kind.SKILL,
            skill,
            inputs,
            on_behalf_of=request.user,
            origin=Task.Origin.USER,
            origin_urn=str(stored.urn),
        )
        messages.success(request, _("Datei abgelegt, %(skill)s läuft.") % {"skill": skill})
    else:
        offered = orchestration.offer_for_upload(
            stored, instruction=instruction, by_user=request.user
        )
        if offered:
            messages.success(request, _("Datei abgelegt. Darf ich vorschlagen …"))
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
    # A PDF opens in the browser's viewer (the link opens a new tab); everything else downloads.
    pdf = upload.is_pdf
    response = FileResponse(
        handle,
        as_attachment=not pdf,
        filename=upload.original_name,
        content_type="application/pdf" if pdf else upload.content_type,
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _agents_raw():
    agents = []
    for folder in all_agent_folders():
        agents.append(
            {
                "name": folder.name,
                "problems": lint_agent(folder),
                "agent_md": _read(folder / "AGENT.md"),
                "agent_yaml": _read(folder / "agent.yaml"),
            }
        )
    return agents


@login_required
def control_room(request):
    tasks = Task.objects.filter(on_behalf_of=request.user)[:50]
    agent_runs = {
        str(run.urn): run
        for run in AgentRun.objects.filter(
            task_urn__in=[str(t.urn) for t in tasks if t.kind == Task.Kind.AGENT]
        )
    }
    rows = [{"task": t, "agent_run": agent_runs.get(t.run_urn)} for t in tasks]
    return render(
        request,
        "web/control_room.html",
        {
            "nav": "control",
            "autonomy": Autonomy.current(),
            "degree": autonomy_degree.overview(request.user),
            "health": health.overview(),
            "ai_budget": ai_budget.overview(),
            "rows": rows,
            "open_count": Task.objects.filter(
                on_behalf_of=request.user, status__in=Task.OPEN
            ).count(),
        },
    )


@login_required
@require_POST
def ai_budget_reconcile(request, pk: int):
    """A person closes an uncertain reservation with the cost the provider billed (ADR 0114)."""
    try:
        ai_budget.reconcile(
            pk, ai_budget.parse_amount(request.POST.get("actual_eur", "")), by_user=request.user
        )
    except ai_budget.ReconcileError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, _("Die Reservierung ist abgeglichen."))
    return redirect(reverse("web:control_room") + "#ki-budget")


@login_required
@require_POST
def autonomy_toggle(request):
    if request.POST.get("paused") == "1":
        orchestration.pause(by_user=request.user)
        messages.success(request, _("Not-Aus: autonome Arbeit ist angehalten."))
    else:
        orchestration.resume(by_user=request.user)
        messages.success(request, _("Jeeves arbeitet wieder selbstständig."))
    target = request.POST.get("next")
    return redirect("web:home" if target == "home" else "web:control_room")


@login_required
@require_POST
def task_cancel(request, pk: int):
    task = get_object_or_404(Task, pk=pk, on_behalf_of=request.user)
    orchestration.cancel(task, by_user=request.user)
    messages.success(request, _("Auftrag abgebrochen."))
    return redirect("web:control_room")


@login_required
@require_POST
def quick_action(request):
    try:
        orchestration.run_quick_action(
            request.POST.get("kind", ""), request.POST.get("name", ""), by_user=request.user
        )
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
    else:
        messages.success(request, _("Sehr wohl, ich kümmere mich darum."))
    return redirect("web:home")


@login_required
@require_POST
def notice_analyse(request, pk: int):
    notice = get_object_or_404(Notice, pk=pk, on_behalf_of=request.user)
    try:
        sentry.analyse(notice, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
    else:
        messages.success(
            request, _("Sehr wohl, ich analysiere den Fehler. Der Vorschlag kommt in den Eingang.")
        )
    return redirect("web:home")


@login_required
@require_POST
def notice_preview(request, pk: int):
    """A KiGis draft's watermarked PDF: a fresh short-lived link from KiGis, never stored."""
    notice = get_object_or_404(Notice, pk=pk, on_behalf_of=request.user)
    try:
        url = kigis_drafts.preview_url(notice, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:home")
    return redirect(url)


@login_required
@require_POST
def notice_send(request, pk: int):
    notice = get_object_or_404(Notice, pk=pk, on_behalf_of=request.user)
    try:
        proposal = kigis_drafts.prepare_send(notice, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
        return redirect("web:home")
    messages.success(
        request,
        _("Sehr wohl. Prüfe Empfänger und Anschreiben, dann „Freigeben“ sendet die Rechnung."),
    )
    return redirect("web:proposal", pk=proposal.pk)


@login_required
@require_POST
def notice_discard(request, pk: int):
    notice = get_object_or_404(Notice, pk=pk, on_behalf_of=request.user)
    if notice.source == home_assistant.PROBLEM_SOURCE:
        notices.dismiss(notice, by_user=request.user)
        messages.success(
            request, _("Ausgeblendet, bis die Störung vorbei ist und wieder auftritt.")
        )
        return redirect("web:house")
    if notice.source == "kigis-drafts":
        notices.dismiss(notice, by_user=request.user)
        messages.success(request, _("Ausgeblendet, solange der Beleg in KiGis ein Entwurf bleibt."))
        return redirect("web:home")
    try:
        sentry.discard_notice(notice, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
    else:
        messages.success(
            request, _("Verworfen. Der Fehler meldet sich erst wieder, wenn er neu auftritt.")
        )
    return redirect("web:home")


@login_required
@require_POST
def suggestion_accept(request, pk: int):
    suggestion = get_object_or_404(Suggestion, pk=pk, on_behalf_of=request.user)
    try:
        orchestration.accept_suggestion(suggestion, by_user=request.user)
    except orchestration.OfferError as exc:
        _offer_problem(request, exc)
    else:
        if suggestion.source_urn.startswith(orchestration.TODO_URN_PREFIX):
            messages.success(
                request,
                _("Sehr wohl: %(label)s. Der Vorschlag kommt zur Freigabe in den Eingang.")
                % {"label": suggestion.label},
            )
        elif archive.followup_for(suggestion.name):
            messages.success(
                request,
                _(
                    "Sehr wohl: %(label)s. Du findest das Dokument danach unter Kontext mit dem "
                    "Etikett „aufbewahren“."
                )
                % {"label": suggestion.label},
            )
        else:
            messages.success(request, _("Sehr wohl: %(label)s.") % {"label": suggestion.label})
    if suggestion.source_urn.startswith(orchestration.TODO_URN_PREFIX):
        return redirect("web:todos")
    return redirect("web:home")


@login_required
@require_POST
def suggestions_dismiss(request, pk: int):
    suggestion = get_object_or_404(Suggestion, pk=pk, on_behalf_of=request.user)
    orchestration.dismiss_suggestions(suggestion.source_urn, by_user=request.user)
    return redirect("web:home")


@login_required
def context_search(request):
    """Search over the whole context (ADR 0056): mail, uploads (also read by vision), Outline,
    filtered by kind and context label; without a query, the newest sources."""
    facets = context.facets()
    form = SourceSearchForm(request.GET or None, kinds=facets["kinds"], contexts=facets["contexts"])
    data = form.cleaned_data if form.is_valid() else {}
    query = (data.get("q") or "").strip()
    kinds, labels = data.get("art") or [], data.get("kontext") or []
    removed = bool(data.get("entfernt"))
    # Advertising, spam and routine notices are hidden from search (ADR 0072); they are only
    # listed, never searched.
    excluded = bool(data.get("ausgeblendet")) and not removed
    listing = removed or excluded
    hits = (
        context.search_sources(query, kinds=kinds, contexts=labels) if query and not listing else []
    )
    page = None
    if not query or listing:
        page = Paginator(
            context.sources(kinds=kinds, contexts=labels, removed=removed, excluded=excluded),
            SOURCES_PER_PAGE,
        ).get_page(request.GET.get("seite"))
    params = request.GET.copy()
    params.pop("seite", None)
    return render(
        request,
        "web/context.html",
        {
            "nav": "context",
            "form": form,
            "query": query,
            "hits": hits,
            "strong_hits": [h for h in hits if not h.weak],
            "weak_hits": [h for h in hits if h.weak],
            "weak_below": settings.JEEVES_SEARCH_WEAK_BELOW,
            "page": page,
            "page_params": params.urlencode(),
            "kind_labels": KIND_LABELS,
            "syncs": SyncState.objects.select_related("connection"),
        },
    )


@login_required
def search_page(request):
    """The global search (ADR 0095): one field in the header, hits from every area of the app,
    grouped by area. Read only; the context page keeps the filters and the full hit list."""
    result = global_search.search(request.GET.get("q") or "", user=request.user)
    return render(
        request,
        "web/search.html",
        {
            "nav": "search",
            "query": result.query,
            "result": result,
            "kind_labels": KIND_LABELS,
        },
    )


SOURCES_PER_PAGE = 30
MATTERS_IN_DOCK = 2
SOURCE_PROBLEMS = {
    "not_offered": gettext_lazy("Das geht bei dieser Quelle nicht."),
    "running": gettext_lazy("Dafür läuft schon ein Auftrag. Einen Moment bitte."),
    "too_long": gettext_lazy("Der Text ist zu lang, um ihn auf einmal zu gliedern."),
    "recipient": gettext_lazy("Die Empfängeradresse ist ungültig."),
    "mailbox": gettext_lazy("Dieses Postfach steht nicht zur Verfügung."),
    "sender": gettext_lazy("Unbekannter Absender."),
    "purpose": gettext_lazy("Unbekannte Aktion."),
    "no_file": gettext_lazy("Anhängen geht nur bei einer gespeicherten Datei."),
    "too_large": gettext_lazy(
        "Die Datei ist für einen Mail-Entwurf zu groß. Schick sie ohne Anhang oder aus Outlook."
    ),
    "no_event": gettext_lazy("Zu dieser Mail gibt es noch keinen Analyse-Auftrag."),
    "not_removed": gettext_lazy("Die Quelle ist nicht entfernt."),
    "not_excluded": gettext_lazy("Die Quelle ist nicht ausgeblendet."),
    "removed": gettext_lazy("Die Quelle ist aus dem Kontext entfernt."),
    "mail_missing": gettext_lazy("Die Mail ist Jeeves nicht mehr bekannt."),
    "mailbox_off": gettext_lazy("Das Postfach oder seine Verbindung ist ausgeschaltet."),
    "graph": gettext_lazy("Outlook hat nicht geantwortet. Versuch es gleich noch einmal."),
    "not_found": gettext_lazy(
        "Die Mail ist nicht mehr im Postfach (gelöscht oder in ein Archiv verschoben)."
    ),
    "no_original": gettext_lazy("Zu dieser Quelle ist kein Original bekannt."),
}


def _source_or_404(urn: str):
    source = sources.get(urn)
    if source is None:
        raise Http404
    return source


def _source_page(request, source, *, forms_in=None, status=200):
    forms_in = forms_in or {}
    mailboxes = todos.reminder_mailboxes()
    offered = sources.options(source)
    mail = sources.mail_of(source)
    # A mail's page also shows what is offered for its attachments (ADR 0092).
    files = {str(u.urn): u.original_name for u in sources.attachment_uploads(source)}
    suggestions = list(
        Suggestion.objects.filter(
            source_urn__in=[source.urn, *files],
            on_behalf_of=request.user,
            status=Suggestion.Status.OFFERED,
        ).order_by("source_urn", "rank", "pk")  # the mail's own offers first
    )
    for suggestion in suggestions:
        suggestion.attachment_name = files.get(suggestion.source_urn, "")
    return render(
        request,
        "web/source.html",
        {
            "nav": "context",
            "source": source,
            "kind_label": KIND_LABELS.get(source.kind, source.kind),
            "text": context.full_text(source.urn),
            "mail": mail,
            "upload": sources.upload_of(source),
            "todo": sources.todo_of(source),
            "attachments": sources.attachments(source),
            "offered": offered,
            "removable": source.kind in sources.REMOVABLE,
            "advice": sources.advice(source),
            "letters": sources.letters(source),
            "word": sources.word_offers(source),
            "structured": sources.structured(source),
            "structure_form": forms_in.get("structure") or StructureForm(prefix="structure"),
            "word_brands": office.brands(),
            "word_brand": office.suggested(source.contexts),
            "runs": sources.runs(source),
            "suggestions": suggestions,
            "unlikely_suggestions": [s for s in suggestions if s.fit == Suggestion.Fit.UNLIKELY],
            "has_original": source.kind in ("mail", "upload", "todo")
            or str((source.metadata or {}).get("url") or "").startswith("https://"),
            "reply_form": forms_in.get("reply") or HintForm(prefix="reply"),
            "forward_form": forms_in.get("forward") or ForwardForm(prefix="forward"),
            "share_form": forms_in.get("share")
            or SourceMailForm(
                prefix="share", mailboxes=mailboxes, with_file=sources.upload_of(source) is not None
            ),
            "answer_form": forms_in.get("answer")
            or SourceMailForm(prefix="answer", mailboxes=mailboxes),
            "letter_form": forms_in.get("letter") or LetterForm(prefix="letter"),
            "mailboxes": mailboxes,
            "known_addresses": todos.known_addresses(),
            "matter_panel": matter_panel(request, source.urn),
            "labels_form": forms_in.get("labels")
            or SourceContextsForm(
                prefix="labels",
                initial={
                    "contexts": ", ".join(source.contexts or []),
                    "remember": sources.label_fact(source),
                },
            ),
            "known_labels": sources.known_labels(source),
        },
        status=status,
    )


@login_required
def source_detail(request, urn: str):
    """One source: full text, link to the original and what can be done with it (ADR 0056)."""
    return _source_page(request, _source_or_404(urn))


@login_required
def source_original(request, urn: str):
    source = _source_or_404(urn)
    try:
        found = sources.original(source)
    except sources.SourceError as exc:
        messages.error(request, SOURCE_PROBLEMS.get(exc.reason, str(exc)))
        return redirect("web:source", urn=source.urn)
    if found.upload is not None:
        return redirect("web:download", pk=found.upload.pk)
    if found.todo is not None:
        return redirect("web:todo", pk=found.todo.pk)
    return redirect(found.url)


SOURCE_DONE = {
    "empfehlung": gettext_lazy("Sehr wohl, ich sehe mir das an. Die Empfehlung steht gleich hier."),
    "antwort": gettext_lazy(
        "Sehr wohl. Die Antwort liegt gleich im Eingang zur Freigabe; danach steht sie als "
        "Entwurf im Mailverlauf in Outlook. Senden musst du sie selbst."
    ),
    "weiterleiten": gettext_lazy(
        "Sehr wohl. Die Weiterleitung liegt gleich im Eingang zur Freigabe; danach steht sie "
        "als Entwurf in Outlook. Senden musst du sie selbst."
    ),
    "mail": gettext_lazy(
        "Sehr wohl. Der Entwurf liegt gleich im Eingang zur Freigabe; danach steht er in "
        "Outlook unter Entwürfe. Senden musst du ihn selbst."
    ),
    "brief": gettext_lazy("Sehr wohl, ich setze den Brief auf. Der Text steht gleich hier."),
    "gliedern": gettext_lazy(
        "Sehr wohl, ich gliedere den Text. Die Word-Datei steht gleich hier zum Herunterladen."
    ),
    "aufgabe": gettext_lazy("Aufgabe angelegt; ich qualifiziere sie."),
    "skills": gettext_lazy("Die passenden Skills stehen jetzt zur Auswahl."),
    "neu-analysieren": gettext_lazy(
        "Sehr wohl, ich gehe die Mail noch einmal durch. Vorschläge landen im Eingang."
    ),
    "entfernen": gettext_lazy(
        "Aus dem Kontext entfernt. Jeeves findet sie nicht mehr; das Original ist unverändert."
    ),
    "wiederherstellen": gettext_lazy("Ich nehme die Quelle wieder in den Kontext auf."),
    "etiketten": gettext_lazy(
        "Sehr wohl, die Etiketten sind geändert. Sie bleiben, auch wenn ich die Quelle neu einlese."
    ),
    "behalten": gettext_lazy("Die Mail bleibt im Kontext. Ich blende sie nicht noch einmal aus."),
}


@login_required
@require_POST
def source_action(request, urn: str, action: str):
    """One action on a source. Writes elsewhere go through a skill and its proposal; nothing
    runs here but the service call."""
    source = _source_or_404(urn)
    if action not in SOURCE_DONE:
        raise Http404
    user, post = request.user, request.POST
    mailboxes = todos.reminder_mailboxes()
    try:
        if action == "empfehlung":
            sources.advise(source, by_user=user)
        elif action == "antwort":
            form = HintForm(post, prefix="reply")
            if not form.is_valid():
                return _source_page(request, source, forms_in={"reply": form}, status=400)
            sources.reply(source, hint=form.cleaned_data["hint"], by_user=user)
        elif action == "weiterleiten":
            form = ForwardForm(post, prefix="forward")
            if not form.is_valid():
                return _source_page(request, source, forms_in={"forward": form}, status=400)
            data = form.cleaned_data
            sources.forward(
                source, to=data["to"], to_name=data["to_name"], hint=data["hint"], by_user=user
            )
        elif action == "mail":
            purpose = post.get("purpose", "")
            prefix = "share" if purpose == "share" else "answer"
            form = SourceMailForm(
                post,
                prefix=prefix,
                mailboxes=mailboxes,
                with_file=prefix == "share" and sources.upload_of(source) is not None,
            )
            if not form.is_valid():
                return _source_page(request, source, forms_in={prefix: form}, status=400)
            data = form.cleaned_data
            sources.mail_about(
                source,
                purpose=purpose,
                mailbox=data["mailbox"],
                to=data["to"],
                to_name=data["to_name"],
                hint=data["hint"],
                attach=bool(data.get("attach")),
                by_user=user,
            )
        elif action == "brief":
            form = LetterForm(post, prefix="letter")
            if not form.is_valid():
                return _source_page(request, source, forms_in={"letter": form}, status=400)
            data = form.cleaned_data
            sources.draft_letter(source, sender=data["sender"], hint=data["hint"], by_user=user)
        elif action == "gliedern":
            form = StructureForm(post, prefix="structure")
            if not form.is_valid():
                return _source_page(request, source, forms_in={"structure": form}, status=400)
            sources.structure(source, hint=form.cleaned_data["hint"], by_user=user)
        elif action == "aufgabe":
            todo = sources.to_todo(source, by_user=user)
            messages.success(request, SOURCE_DONE[action])
            return redirect("web:todo", pk=todo.pk)
        elif action == "skills":
            sources.offer_skills(source, instruction=post.get("instruction", ""), by_user=user)
        elif action == "etiketten":
            form = SourceContextsForm(post, prefix="labels")
            if not form.is_valid():
                return _source_page(request, source, forms_in={"labels": form}, status=400)
            done = sources.set_contexts(
                source,
                form.cleaned_data["contexts"],
                remember=form.cleaned_data["remember"],
                by_user=user,
            )
            if done.fact is not None:
                messages.success(request, _("Gemerkt: ich lege das als Fakt ab."))
        elif action == "neu-analysieren":
            sources.reanalyse(source, by_user=user)
        elif action == "entfernen":
            sources.remove(source, by_user=user)
        elif action == "wiederherstellen":
            sources.restore(source, by_user=user)
        elif action == "behalten":
            sources.keep(source, by_user=user)
    except sources.SourceError as exc:
        messages.error(request, SOURCE_PROBLEMS.get(exc.reason, str(exc)))
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
    else:
        messages.success(request, SOURCE_DONE[action])
    return redirect("web:source", urn=source.urn)


@login_required
def house_page(request):
    """What Home Assistant reports: problems, updates and the monthly energy reports (ADR
    0100). Shows what is stored; a page view never calls Home Assistant."""
    board = home_assistant.overview(request.user)
    this_month = home_assistant.month_start(timezone.localdate())
    months = [home_assistant.add_months(this_month, -n) for n in range(1, 13)]
    return render(
        request,
        "web/house.html",
        {"nav": "house", **board, "months": months},
    )


@login_required
@require_POST
def house_energy(request):
    """Build the report of one past month on the person's click (e.g. to fill earlier
    months). Reads Home Assistant once; replaces an existing report of that month."""
    from datetime import date

    try:
        year, month = (int(part) for part in request.POST.get("month", "").split("-")[:2])
        day = date(year, month, 1)
    except ValueError:
        messages.error(request, _("Unbekannter Monat."))
        return redirect("web:house")
    try:
        report = home_assistant.build(day, user=request.user)
    except home_assistant.EnergyError as exc:
        reasons = {
            "not_configured": _("Der Stromzähler ist an der Verbindung nicht eingetragen."),
            "tools_not_read": _(
                "ha_get_history und ha_get_state sind nicht als lesend eingestuft."
            ),
            "month_not_over": _("Der Monat ist noch nicht vorbei."),
            "no_statistics": _("Home Assistant hat für diesen Monat keine Statistik."),
            "unit": _("Der Zähler liefert keine Energie-Einheit (Wh, kWh, MWh)."),
        }
        messages.error(
            request, reasons.get(exc.reason, _("Home Assistant war nicht zu erreichen."))
        )
    else:
        messages.success(request, _("%(title)s erstellt.") % {"title": report.title})
    return redirect(reverse("web:house") + "#energie")


@login_required
def memory_page(request):
    proposed = list(Fact.objects.filter(status=Fact.Status.PROPOSED).select_related("supersedes"))
    confirmed = list(Fact.objects.filter(status=Fact.Status.CONFIRMED).order_by("-decided_at"))
    similar = memory.similar_facts()
    for fact in proposed + confirmed:
        fact.similar = [
            other for other in similar.get(fact.pk, []) if other.pk != fact.supersedes_id
        ]
    return render(
        request,
        "web/memory.html",
        {
            "nav": "memory",
            "proposed": proposed,
            "confirmed": confirmed,
            "experiences": Experience.objects.all(),
        },
    )


def _labels(raw: str) -> list[str]:
    return sorted({part.strip().lower() for part in raw.split(",") if part.strip()})[:10]


@login_required
@require_POST
def fact_add(request):
    try:
        memory.add_fact(
            request.POST.get("text", ""),
            by_user=request.user,
            contexts=_labels(request.POST.get("contexts", "")),
        )
        messages.success(request, _("Fakt gespeichert."))
    except memory.MemoryError:
        messages.error(request, _("Bitte einen Fakt eintragen."))
    return redirect("web:memory")


@login_required
@require_POST
def fact_decide(request, pk: int, decision: str):
    if decision not in ("confirm", "reject", "retire"):
        raise Http404
    fact = get_object_or_404(Fact, pk=pk, on_behalf_of=request.user)
    try:
        memory.decide(fact, decision, by_user=request.user)
    except memory.MemoryError:
        messages.error(request, _("Dieser Fakt wurde bereits entschieden."))
    return redirect("web:memory")


OAUTH_SESSION_KEY = "jeeves_oauth_pending"


TOOL_FILTERS = ("verbindung", "einstufung", "q")


def _tool_filters(params) -> dict:
    """Filters of the tool list. Without any, unclassified tools are shown."""
    filters = {key: (params.get(key) or "").strip() for key in TOOL_FILTERS}
    if "einstufung" not in params:
        filters["einstufung"] = Tool.Classification.UNCLASSIFIED
    return filters


def _tool_rows(filters: dict) -> list[dict]:
    tools = Tool.objects.select_related("connection").filter(removed_at__isnull=True)
    if filters["verbindung"].isdigit():
        tools = tools.filter(connection_id=int(filters["verbindung"]))
    if filters["einstufung"] in Tool.Classification.values:
        tools = tools.filter(classification=filters["einstufung"])
    if filters["q"]:
        tools = tools.filter(name__icontains=filters["q"])
    labels = dict(Tool.Classification.choices)
    rows = []
    for tool in tools:
        suggestion = catalogue.suggest_classification(tool)
        rows.append(
            {
                "tool": tool,
                "suggestion": suggestion,
                "suggestion_label": labels.get(suggestion, ""),
                "destructive": (tool.annotations or {}).get("destructiveHint") is True,
            }
        )
    return rows


@login_required
def connections_page(request):
    connections = Connection.objects.select_related("sync_state", "oauth").prefetch_related("tools")
    rows = []
    for connection in connections:
        grant = getattr(connection, "oauth", None)
        tools = list(connection.tools.all())
        rows.append(
            {
                "connection": connection,
                "uses_oauth": (connection.config or {}).get("auth") == "oauth",
                "grant": grant,
                "sync": getattr(connection, "sync_state", None),
                "tools": len([t for t in tools if t.removed_at is None]),
                "unclassified": len(
                    [
                        t
                        for t in tools
                        if t.removed_at is None and t.classification == "unclassified"
                    ]
                ),
            }
        )
    filters = _tool_filters(request.GET)
    return render(
        request,
        "web/connections.html",
        {
            "nav": "connections",
            "rows": rows,
            "tool_connections": [
                r["connection"] for r in rows if r["connection"].kind in ("mcp", "m365")
            ],
            "filters": filters,
            "tool_rows": _tool_rows(filters),
            "classifications": Tool.Classification.choices,
            "classify_form": ToolClassifyForm(),
        },
    )


@login_required
@require_POST
def tools_classify(request):
    """Classify the ticked tools. Only what a person ticked, with the fingerprint they saw."""
    form = ToolClassifyForm(request.POST)
    filters = _tool_filters(request.POST)
    back = reverse("web:connections") + "?" + urlencode(filters) + "#werkzeuge"
    if not form.is_valid():
        messages.error(request, _("Bitte mindestens ein Werkzeug und eine Einstufung wählen."))
        return redirect(back)
    report = catalogue.classify_tools(
        form.cleaned_data["tools"], form.cleaned_data["classification"], by_user=request.user
    )
    if report.classified:
        messages.success(
            request,
            _("%(count)d Werkzeuge eingestuft.") % {"count": len(report.classified)},
        )
    if report.skipped:
        messages.warning(
            request,
            _(
                "%(count)d Werkzeuge übersprungen (inzwischen geändert oder ohne Vorschlag): "
                "%(names)s"
            )
            % {"count": len(report.skipped), "names": ", ".join(report.skipped)},
        )
    return redirect(back)


def _oauth_error_text(prefix: str, exc) -> str:
    """Reason code plus, where the server sent one, its own explanation (shown escaped)."""
    if exc.detail:
        return _("%(prefix)s (%(reason)s): %(detail)s") % {
            "prefix": prefix,
            "reason": exc.reason,
            "detail": exc.detail,
        }
    return _("%(prefix)s (%(reason)s).") % {"prefix": prefix, "reason": exc.reason}


def _redirect_uri(request) -> str:
    uri = request.build_absolute_uri(reverse("web:oauth_callback"))
    if not uri.startswith("https://") and not settings.DEBUG:
        raise oauth.OAuthError("Jeeves must be served over https.", reason="not_https")
    return uri


@login_required
@require_POST
def connection_login(request, pk: int):
    connection = get_object_or_404(Connection, pk=pk, kind=Connection.Kind.MCP)
    try:
        url, pending = oauth.start(
            connection, redirect_uri=_redirect_uri(request), by_user=request.user
        )
    except oauth.OAuthError as exc:
        messages.error(request, _oauth_error_text(_("Anmeldung nicht möglich"), exc))
        return redirect("web:connections")
    request.session[OAUTH_SESSION_KEY] = pending.as_dict()
    return redirect(url)


@login_required
def oauth_callback(request):
    pending = request.session.pop(OAUTH_SESSION_KEY, None)
    if request.GET.get("error"):
        detail = oauth.describe_error(
            request.GET.get("error"), request.GET.get("error_description")
        )
        messages.error(request, _("Anmeldung abgebrochen: %(detail)s") % {"detail": detail})
        return redirect("web:connections")
    try:
        grant = oauth.finish(
            pending,
            state=request.GET.get("state", ""),
            code=request.GET.get("code", ""),
            by_user=request.user,
        )
    except oauth.OAuthError as exc:
        messages.error(request, _oauth_error_text(_("Anmeldung fehlgeschlagen"), exc))
        return redirect("web:connections")
    messages.success(request, _("%(name)s ist verbunden.") % {"name": grant.connection.name})
    return redirect("web:connections")


@login_required
@require_POST
def connection_sync_tools(request, pk: int):
    connection = get_object_or_404(
        Connection,
        pk=pk,
        kind__in=[Connection.Kind.MCP, Connection.Kind.M365, Connection.Kind.WEB],
    )
    try:
        sync_connection_tools(connection, on_behalf_of=request.user)
        messages.success(
            request, _("Werkzeuge abgeglichen. Neue Werkzeuge sind gesperrt, bis du sie einstufst.")
        )
    except McpError as exc:
        message = _("Abgleich fehlgeschlagen (%(reason)s).") % {"reason": exc.error_type}
        hint = SYNC_HINTS.get(exc.error_type)
        messages.error(request, f"{message} {hint}" if hint else message)
    return redirect("web:connections")


def _draft_dict(draft: SkillDraft) -> dict:
    return {
        "pk": draft.pk,
        "name": draft.name,
        "note": draft.note,
        "problems": draft.problems,
        "skill_md": draft.skill_md,
        "jeeves_yaml": draft.jeeves_yaml,
        "created_at": draft.created_at,
    }


@login_required
@require_POST
def draft_decide(request, pk: int, decision: str):
    if decision not in ("accept", "discard"):
        raise Http404
    draft = get_object_or_404(SkillDraft, pk=pk, on_behalf_of=request.user)
    try:
        if decision == "accept":
            skill_drafts.accept(draft, by_user=request.user)
            messages.success(request, _("Skill %(name)s ist aktiv.") % {"name": draft.name})
        else:
            skill_drafts.discard(draft, by_user=request.user)
    except skill_drafts.DraftError as exc:
        messages.error(request, _("Nicht möglich (%(reason)s).") % {"reason": exc.reason})
    return redirect("web:studio")


SKILL_CHAT_ERRORS = {
    "timeout": gettext_lazy("Die Antwort hat zu lange gedauert."),
    "unclear": gettext_lazy("Jeeves konnte mit der Beschreibung nichts anfangen."),
    "no_questions": gettext_lazy("Die Rückfragen waren leer."),
    "result_invalid": gettext_lazy("Die Antwort war kein lesbarer Entwurf."),
    "repo_skill": gettext_lazy("Der Name gehört einem Skill aus dem Repository."),
    "skill_invalid": gettext_lazy("Der Autoren-Skill selbst ist ungültig."),
}


@login_required
@require_POST
def skill_chat_start(request):
    form = SkillChatForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Bitte beschreibe, was der Skill tun soll."))
        return redirect("web:studio")
    try:
        chat = skill_authoring.start(form.cleaned_data["text"], by_user=request.user)
    except orchestration.OfferError as exc:
        messages.error(request, str(exc))
        return redirect("web:studio")
    return redirect("web:skill_chat", pk=chat.pk)


@login_required
def skill_chat(request, pk: int):
    chat = get_object_or_404(SkillChat, pk=pk, on_behalf_of=request.user)
    draft = chat.draft
    accepted = draft is not None and draft.status == SkillDraft.Status.ACCEPTED
    return render(
        request,
        "web/skill_chat.html",
        {
            "nav": "studio",
            "chat": chat,
            "draft": draft,
            "draft_open": draft is not None and draft.status == SkillDraft.Status.DRAFT,
            "accepted": accepted,
            "offered_where": skill_authoring.offered_where(draft.name) if accepted else [],
            "form": SkillChatForm(),
            "costs": skill_authoring.costs(chat),
            "error_text": SKILL_CHAT_ERRORS.get(chat.error_type, chat.error_type),
        },
    )


@login_required
@require_POST
def skill_chat_action(request, pk: int, action: str):
    chat = get_object_or_404(SkillChat, pk=pk, on_behalf_of=request.user)
    try:
        if action == "antwort":
            form = SkillChatForm(request.POST)
            if not form.is_valid():
                messages.error(request, _("Bitte schreib eine Antwort."))
                return redirect("web:skill_chat", pk=chat.pk)
            skill_authoring.reply(chat, form.cleaned_data["text"], by_user=request.user)
        elif action == "uebernehmen":
            chat = skill_authoring.accept(chat, by_user=request.user)
            messages.success(request, _("Skill %(name)s ist aktiv.") % {"name": chat.draft.name})
        elif action == "beenden":
            skill_authoring.close(chat, by_user=request.user)
            return redirect("web:studio")
        else:
            raise Http404
    except orchestration.OfferError as exc:
        messages.error(request, str(exc))
    return redirect("web:skill_chat", pk=chat.pk)


def _shared_text(params) -> str:
    """Text handed over by the phone's share sheet (PWA share target): title, text and link."""
    seen: list[str] = []
    for key in ("title", "text", "url"):
        part = params.get(key, "").strip()
        if part and not any(part in other for other in seen):
            seen.append(part)
    return "\n".join(seen)[: todos.TEXT_MAX]


FOLLOW_UP_DAYS = (1, 3, 7, 14)


@login_required
def todos_page(request):
    """Capture first (one field, focused), then the open todos, most urgent first."""
    shared = _shared_text(request.GET)
    return render(
        request,
        "web/todos.html",
        {
            "nav": "todos",
            "form": TodoCaptureForm(initial={"text": shared} if shared else None),
            "shared": bool(shared),
            "open_todos": todos.open_todos(request.user),
            "closed": todos.recently_closed(request.user),
        },
    )


@login_required
@require_POST
def todo_capture(request):
    form = TodoCaptureForm(request.POST)
    back = "web:home" if request.POST.get("next") == "home" else "web:todos"
    if not form.is_valid():
        messages.error(request, _("Die Aufgabe ist leer oder zu lang."))
        return redirect(back)
    try:
        todos.capture(form.cleaned_data["text"], by_user=request.user)
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
    else:
        messages.success(request, _("Notiert. Ich qualifiziere die Aufgabe gleich."))
    return redirect(back)


@login_required
def todo_detail(request, pk: int):
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    if request.method == "POST":
        form = TodoForm(request.POST, instance=Todo.objects.get(pk=todo.pk))
        if form.is_valid():
            todos.update(todo, form.cleaned_data, by_user=request.user)
            messages.success(request, _("Gespeichert."))
            return redirect("web:todo", pk=todo.pk)
    else:
        form = TodoForm(instance=todo)
    return _todo_page(request, todo, form=form)


def _todo_page(request, todo, *, form=None, reminder_form=None, case_form=None, status=200):
    mailboxes = todos.reminder_mailboxes()
    case_offered = casework.todo_offered(todo)
    if case_form is None and case_offered:
        case_form = TodoCaseForm(
            prefix="case", mailboxes=mailboxes, candidates=casework.recipient_candidates(todo)
        )
    case_run = casework.todo_case_run(todo)
    if reminder_form is None:
        reminder_form = ReminderForm(
            mailboxes=mailboxes,
            initial={"follow_up_on": timezone.localdate() + timedelta(days=7)},
        )
    return render(
        request,
        "web/todo.html",
        {
            "nav": "todos",
            "todo": todo,
            "form": form or TodoForm(instance=todo),
            "suggestions": todos.offers(todo),
            "reminder_form": reminder_form,
            "reminder_ready": bool(mailboxes) and bool(settings.JEEVES_TODO_REMINDER_SKILL),
            "known_addresses": todos.known_addresses() if mailboxes else [],
            "follow_up_days": FOLLOW_UP_DAYS,
            "matter_panel": matter_panel(request, str(todo.urn)),
            "case_offered": case_offered,
            "case_running": not case_offered and todo.is_open,
            "case_form": case_form,
            "case_file": casework.case_file(case_run),
            "case_proposals": casework.case_proposals(case_run),
        },
        status=status,
    )


@login_required
@require_POST
def todo_case_work(request, pk: int):
    """Hand a todo to the case worker, who works it to its end (ADR 0104)."""
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    mailboxes = todos.reminder_mailboxes()
    form = TodoCaseForm(
        request.POST,
        prefix="case",
        mailboxes=mailboxes,
        candidates=casework.recipient_candidates(todo),
    )
    if not form.is_valid():
        return _todo_page(request, todo, case_form=form, status=400)
    data = form.cleaned_data
    try:
        casework.start_todo(
            todo,
            by_user=request.user,
            hint=data["hint"],
            mailbox=data["mailbox"] if data["to"] else None,
            to=data["to"],
            to_name=data["to_name"],
        )
    except orchestration.OfferError as exc:
        if exc.reason == "already_running":
            messages.error(request, _("Der Fallbearbeiter arbeitet schon daran."))
        else:
            _offer_problem(request, exc)
        return redirect("web:todo", pk=todo.pk)
    messages.success(
        request,
        _(
            "Sehr wohl, der Fallbearbeiter übernimmt die Aufgabe. Was er herausfindet, steht "
            "hier in der Fallakte; alles mit Außenwirkung kommt zur Freigabe in den Eingang."
        ),
    )
    return redirect("web:todo", pk=todo.pk)


@login_required
@require_POST
def todo_reminder(request, pk: int):
    """Queue a reminder mail for a todo (ADR 0055). It reaches Outlook only as a draft, and only
    after the proposal is approved in the inbox."""
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    form = ReminderForm(request.POST, mailboxes=todos.reminder_mailboxes())
    if not form.is_valid():
        return _todo_page(request, todo, reminder_form=form, status=400)
    data = form.cleaned_data
    try:
        todos.draft_reminder(
            todo,
            mailbox=data["mailbox"],
            to=data["to"],
            to_name=data["to_name"],
            hint=data["hint"],
            follow_up_on=data["follow_up_on"],
            by_user=request.user,
        )
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
    else:
        messages.success(
            request,
            _(
                "Sehr wohl. Der Entwurf liegt gleich im Eingang zur Freigabe; erst danach lege "
                "ich ihn in Outlook unter Entwürfe ab. Senden musst du ihn selbst."
            ),
        )
    return redirect("web:todo", pk=todo.pk)


@login_required
@require_POST
def todo_action(request, pk: int, action: str):
    todo = get_object_or_404(Todo, pk=pk, on_behalf_of=request.user)
    try:
        if action == "erledigt":
            todos.done(todo, by_user=request.user)
            messages.success(request, _("Erledigt."))
        elif action == "oeffnen":
            todos.reopen(todo, by_user=request.user)
            messages.success(request, _("Wieder offen."))
        elif action == "qualifizieren":
            todos.qualify(todo, by_user=request.user)
            messages.success(request, _("Sehr wohl, ich qualifiziere die Aufgabe neu."))
        elif action == "wiedervorlage":
            days = request.POST.get("days", "")
            if days == "":
                todos.set_follow_up(todo, None, by_user=request.user)
                messages.success(request, _("Wiedervorlage entfernt."))
            elif days.isdigit() and int(days) in FOLLOW_UP_DAYS:
                day = timezone.localdate() + timedelta(days=int(days))
                todos.set_follow_up(todo, day, by_user=request.user)
                messages.success(
                    request,
                    _("Wiedervorlage am %(day)s.") % {"day": day.strftime("%d.%m.%Y")},
                )
            else:
                raise Http404
        else:
            raise Http404
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
    if request.POST.get("next") == "list":
        return redirect("web:todos")
    return redirect("web:todo", pk=todo.pk)


def manifest(request):
    """Web app manifest: installable app, a shortcut to capture a todo and a share target."""
    todos_url = reverse("web:todos")
    icons = [
        {
            "src": static(f"jeeves/icon-{size}.png"),
            "sizes": f"{size}x{size}",
            "type": "image/png",
            "purpose": "any",
        }
        for size in (192, 512)
    ]
    data = {
        "name": "Jeeves",
        "short_name": "Jeeves",
        "lang": "de",
        "id": "/",
        "start_url": reverse("web:home"),
        "scope": "/",
        "display": "standalone",
        "background_color": "#0f1218",
        "theme_color": "#0f1218",
        "icons": icons,
        "shortcuts": [
            {
                "name": str(_("Aufgabe erfassen")),
                "short_name": str(_("Aufgabe")),
                "url": todos_url,
                "icons": icons[:1],
            },
            {
                "name": str(_("Morgen-Briefing")),
                "short_name": str(_("Briefing")),
                "url": reverse("web:briefing"),
                "icons": icons[:1],
            },
        ],
        "share_target": {
            "action": todos_url,
            "method": "GET",
            "params": {"title": "title", "text": "text", "url": "url"},
        },
    }
    response = JsonResponse(data, json_dumps_params={"ensure_ascii": False})
    response["Content-Type"] = "application/manifest+json"
    return response


# Push notifications (ADR 0082)

PUSH_PROBLEMS = {
    "not_configured": gettext_lazy("Push ist auf diesem Server noch nicht eingerichtet."),
    "invalid": gettext_lazy("Dieses Gerät meldet einen unbekannten Push-Dienst."),
    "too_many": gettext_lazy("Es sind schon zu viele Geräte eingerichtet."),
    "no_device": gettext_lazy("Noch kein Gerät eingerichtet."),
}


@login_required
def profile_page(request):
    """Personal settings of the signed-in person (name, e-mail); sign out sits in the menu."""
    form = ProfileForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Einstellungen gespeichert."))
        return redirect("web:profile")
    return render(request, "web/profile.html", {"nav": "profile", "form": form})


@login_required
def push_page(request):
    prefs = push_service.settings_for(request.user)
    if request.method == "POST":
        form = PushSettingsForm(request.POST)
        if form.is_valid():
            push_service.update_settings(request.user, by_user=request.user, **form.cleaned_data)
            messages.success(request, _("Einstellungen gespeichert."))
            return redirect("web:push")
    else:
        form = PushSettingsForm(
            initial={
                name: getattr(prefs, name)
                for name in (
                    "needs",
                    "health",
                    "due",
                    "house",
                    "show_titles",
                    "quiet_from",
                    "quiet_until",
                )
            }
        )
    return render(
        request,
        "web/push.html",
        {
            "nav": "profile",
            "form": form,
            "prefs": prefs,
            "configured": webpush.configured(),
            "public_key": webpush.public_key(),
            "devices": PushSubscription.objects.filter(on_behalf_of=request.user),
            "paused": Autonomy.current().paused,
        },
    )


def _json_body(request) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


@login_required
@require_POST
def push_subscribe(request):
    data = _json_body(request)
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    try:
        sub = push_service.subscribe(
            request.user,
            endpoint=str(data.get("endpoint") or ""),
            p256dh=str(keys.get("p256dh") or ""),
            auth=str(keys.get("auth") or ""),
            user_agent=request.headers.get("User-Agent", ""),
        )
    except push_service.PushError as exc:
        return JsonResponse(
            {"ok": False, "error": str(PUSH_PROBLEMS.get(exc.reason, exc.reason))}, status=400
        )
    return JsonResponse({"ok": True, "device": sub.pk, "label": sub.label})


@login_required
@require_POST
def push_unsubscribe(request):
    """Remove a device: by its row (button in the list) or by endpoint (this browser)."""
    pk = request.POST.get("device")
    if pk is not None:
        if not pk.isdigit():
            raise Http404
        push_service.unsubscribe(request.user, pk=int(pk))
        messages.success(request, _("Gerät entfernt."))
        return redirect("web:push")
    endpoint = str(_json_body(request).get("endpoint") or "")
    removed = bool(endpoint) and push_service.unsubscribe(request.user, endpoint=endpoint)
    return JsonResponse({"ok": True, "removed": removed})


@login_required
@require_POST
def push_test(request):
    try:
        counts = push_service.send_test(request.user)
    except push_service.PushError as exc:
        messages.error(request, PUSH_PROBLEMS.get(exc.reason, exc.reason))
    else:
        if counts["ok"]:
            messages.success(
                request, _("Testnachricht an %(n)d Gerät(e) gesendet.") % {"n": counts["ok"]}
            )
        else:
            messages.error(request, _("Kein Gerät hat die Testnachricht angenommen."))
    return redirect("web:push")


def service_worker(request):
    """The service worker, served from the root so its scope is the whole app. Public: it
    holds no data, only shows pushes and opens their link."""
    response = render(
        request,
        "web/sw.js",
        {"icon": static("jeeves/icon-192.png")},
        content_type="application/javascript",
    )
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response


# --- Info: mails sorted as information (ADR 0062) ---------------------------------------------


def _info_next(request, item=None):
    target = request.POST.get("next", "")
    if target == "home":
        return redirect("web:home")
    if target == "detail" and item is not None:
        return redirect("web:info_detail", pk=item.mail.pk)
    return redirect("web:info")


def _info_list_context(user) -> dict:
    return {
        "nav": "info",
        "items": info_mails.open_items(user),
        "recent": info_mails.recently_acknowledged(user),
        "days": settings.JEEVES_INFO_DAYS,
    }


def _info_swap(request):
    """Answer an HTMX tick with the region it came from, instead of a redirect.

    A full reload jumps back to the top of the page, and the next entry has to be scrolled to
    again. The dashboard card is swapped as a whole (``#info``), the list page as its open and
    recent sections (``#info-list``). Without HTMX the plain form post redirects as before.
    """
    if request.POST.get("next") == "home":
        return render(request, "web/_info.html", {"info": info_mails.board(request.user)})
    return render(request, "web/_info_list.html", _info_list_context(request.user))


@login_required
def info_page(request):
    return render(request, "web/info.html", _info_list_context(request.user))


@login_required
def info_detail(request, pk: int):
    item = info_mails.get(request.user, pk)
    if item is None:
        raise Http404
    return render(
        request,
        "web/info_detail.html",
        {
            "nav": "info",
            "item": item,
            "todo_text": info_mails.todo_text(item),
            "fact": info_mails.suggested_fact(item),
            # A request often belongs to a topic (ADR 0069): the same panel as on the source.
            "matter_panel": matter_panel(request, item.mail_urn),
        },
    )


@login_required
@require_POST
def info_all_seen(request):
    count = info_mails.acknowledge_all(request.user)
    messages.success(request, _("%(n)s Infos zur Kenntnis genommen.") % {"n": count})
    return _info_next(request)


@login_required
@require_POST
def info_action(request, pk: int, action: str):
    item = info_mails.get(request.user, pk)
    if item is None:
        raise Http404
    htmx = request.headers.get("HX-Request") == "true"
    if action == "gesehen":
        info_mails.acknowledge(item, by_user=request.user)
        if htmx:
            return _info_swap(request)
        messages.success(request, _("Zur Kenntnis genommen."))
    elif action == "zurueck":
        info_mails.reopen(item, by_user=request.user)
        if htmx:
            return _info_swap(request)
        messages.success(request, _("Die Info steht wieder in der Liste."))
    elif action == "aufgabe":
        text = request.POST.get("text") or info_mails.todo_text(item)
        try:
            todo = info_mails.create_todo(item, text, by_user=request.user)
        except todos.TodoError as exc:
            messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
            return redirect("web:info_detail", pk=pk)
        messages.success(
            request,
            _("Aufgabe angelegt: %(title)s. Ich qualifiziere sie gleich.") % {"title": todo.title},
        )
    elif action == "umordnen":
        remember = request.POST.get("remember", "") if request.POST.get("learn") else ""
        try:
            outcome = info_mails.follow_up(
                item, request.POST.get("option", ""), by_user=request.user, remember=remember
            )
        except orchestration.OfferError as exc:
            _offer_problem(request, exc)
            return redirect("web:info_detail", pk=pk)
        except approvals.ProposalError as exc:
            _report(request, exc)
            return redirect("web:info_detail", pk=pk)
        message = _("Sehr wohl: %(label)s. Der Vorschlag kommt zur Freigabe in den Eingang.") % {
            "label": outcome.option.label
        }
        if outcome.fact is not None:
            message += " " + _("Für künftig gemerkt.")
        messages.success(request, message)
    else:
        raise Http404
    return _info_next(request, item)
