"""Inbox pages ("Eingang"): proposals with their approval, correction and follow-ups
(ADR 0051, ADR 0060, ADR 0073, ADR 0075, ADR 0098), and the notices listed there
(ADR 0036, ADR 0040, ADR 0058).

No business logic here: approving goes through ``jeeves.approvals.service``, everything else
through ``jeeves.orchestration``.
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.context.models import Source
from jeeves.orchestration import (
    capability_checks,
    casework,
    improvement_agents,
    improvement_issues,
    kigis_drafts,
    missing_rules,
    notices,
    outgoing_mail,
    reclassify,
    sentry,
    social_posts,
    sources,
    todos,
)
from jeeves.orchestration import house as home_assistant
from jeeves.orchestration import service as orchestration
from jeeves.orchestration import unclear as unclear_proposals
from jeeves.orchestration import uploads as upload_hand_on
from jeeves.orchestration.models import ChatConversation, Notice, SupportCase
from jeeves.skills.models import SkillRun

from .common import TODO_PROBLEMS, _offer_problem, _own_proposals, _report
from .matters import matter_panel
from .support import _support_problem


def _improvement_handoff(proposal) -> bool:
    """Outbound approvals of an improvement (GitHub issue, agent stage): changed and sent again
    only from the improvement, never through the generic correction or repropose (ADR 0133,
    ADR 0135)."""
    return proposal.skill == improvement_issues.SKILL or improvement_agents.is_agent_skill(
        proposal.skill
    )


def _back(request, pk: int, *, inbox: bool = False):
    """After a decision: back to the chat whose tile was clicked (ADR 0146), else the page."""
    chat = request.POST.get("chat", "")
    if (
        chat.isdigit()
        and ChatConversation.objects.filter(pk=int(chat), on_behalf_of=request.user).exists()
    ):
        return redirect(f"{reverse('web:conversation', args=[int(chat)])}#vorschlag-{pk}")
    return redirect("web:inbox") if inbox else redirect("web:proposal", pk=pk)


def _improvement_of(proposal):
    return improvement_issues.owner_of(proposal) or improvement_agents.owner_of(proposal)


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
    # Opened from the home page (ADR 0122): the way back survives the decision's redirect.
    if request.GET.get("von") == "start":
        request.session["back_home"] = proposal.pk
    return render(
        request,
        "web/proposal.html",
        {
            "nav": "inbox",
            "back_home": request.session.get("back_home") == proposal.pk,
            "proposal": proposal,
            "actions": actions,
            "open_states": list(Proposal.OPEN),
            "run": run,
            "run_result": json.dumps(run.result, ensure_ascii=False, indent=2) if run else "",
            "step_proposals": step_proposals,
            "has_mail_editor": proposal.status == Proposal.Status.PENDING
            and any(a["mail_body"] for a in actions),
            "can_repropose": not _improvement_handoff(proposal)
            and approvals.can_repropose(proposal),
            "improvement": _improvement_of(proposal),
            "improvement_issue": _improvement_handoff(proposal),
            "improvement_agent": improvement_agents.is_agent_skill(proposal.skill),
            "limits_reached": approvals.limits_reached(proposal),
            "capability_check": capability_checks.latest(proposal, request.user),
            "retried_by": Proposal.objects.filter(retry_of=proposal).first(),
            "sentry_issue": sentry.short_id_of(proposal),
            "sentry_notice": sentry.notice_of(proposal),
            "sentry_take_over": sentry.can_take_over(proposal),
            "sentry_research": sentry.research_offered(),
            "sentry_resolve": sentry.resolve_offered(),
            "kigis_send": kigis_drafts.send_view(proposal),
            "social": social_posts.post_view(proposal),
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
    """For a proposal that only lacks a rule target (ADR 0041, ADR 0139): a prefilled link to
    create the rule and, outside Sentry (it has its own), "Neu analysieren"."""
    missing = missing_rules.of(proposal)
    if missing is None:
        return {}
    conditions = (
        [{"field": missing.condition_field, "op": "eq", "value": missing.condition_value}]
        if missing.condition_field
        else []
    )
    sentry_project = sentry.missing_rule_project(proposal)
    query = urlencode(
        {
            "name": f"Sentry {sentry_project} → Agira"
            if sentry_project
            else missing_rules.rule_name(missing),
            "skill": missing.skill,
            "conditions": json.dumps(conditions),
            "effect": json.dumps({"targets": dict.fromkeys(missing.targets, 0)}),
        }
    )
    return {
        "missing_rule": missing,
        "missing_rule_project": sentry_project,
        "missing_rule_reanalyse": not sentry_project and missing_rules.reanalyse_offered(proposal),
        "rule_add_url": f"{reverse('admin:jeeves_rules_rule_add')}?{query}",
    }


@login_required
@require_POST
def proposal_missing_rule_reanalyse(request, pk: int):
    """Run the skill again after the missing rule was added (ADR 0139)."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        task = missing_rules.reanalyse(proposal, by_user=request.user)
    except orchestration.OfferError as exc:
        messages.error(request, str(exc))
        return redirect("web:proposal", pk=pk)
    messages.success(
        request,
        _(
            "Sehr wohl, ich analysiere neu (%(task)s). Der neue Vorschlag erscheint im Eingang, "
            "sobald der Lauf fertig ist."
        )
        % {"task": task.urn},
    )
    return redirect("web:inbox")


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
            validate=improvement_agents.validate_approval,
        )
    except approvals.ProposalError as exc:
        if exc.reason == "agent_pull_stale":
            messages.error(request, _("Dieser Pull Request ist nicht mehr zugeordnet oder offen."))
        else:
            _report(request, exc)
    else:
        if proposal.status == Proposal.Status.EXECUTED:
            messages.success(request, _("Freigegeben und ausgeführt."))
        else:
            messages.error(request, _("Freigegeben, aber eine Aktion ist fehlgeschlagen."))
    return _back(request, pk)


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
    return _back(request, pk, inbox=True)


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
    if _improvement_handoff(proposal):
        messages.error(request, _("Bearbeite den Text am Verbesserungsvorschlag."))
        return _back(request, pk)
    try:
        index = int(request.POST.get("action_index", ""))
        arguments = json.loads(request.POST.get("arguments", ""))
        if not isinstance(arguments, dict) or not 0 <= index < len(proposal.actions):
            raise ValueError
    except ValueError:
        messages.error(request, _("Die Korrektur ist kein gültiges JSON-Objekt."))
        return _back(request, pk)
    try:
        approvals.correct(proposal, by_user=request.user, action_index=index, arguments=arguments)
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        messages.success(request, _("Korrektur gespeichert. Bitte jetzt freigeben."))
    return _back(request, pk)


@login_required
@require_POST
def proposal_mail_body(request, pk: int):
    """The HTML editor of a mail action (ADR 0073): save the body, or save and approve.
    Files picked in the editor's form go along (ADR 0098): they are attached after the body is
    saved and before approving, so a picked file is never silently left behind."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    try:
        index = int(request.POST.get("action_index", ""))
    except ValueError:
        index = -1
    files = request.FILES.getlist("files")
    try:
        proposal = approvals.correct_mail_body(
            proposal,
            by_user=request.user,
            action_index=index,
            html=request.POST.get("html", ""),
            expected_fingerprint=request.POST.get("fingerprint", ""),
        )
        if files:
            proposal = outgoing_mail.attach_uploaded(
                proposal,
                files,
                by_user=request.user,
                action_index=index,
                expected_fingerprint=proposal.fingerprint,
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
        return _back(request, pk)
    if "approve" not in request.POST:
        messages.success(
            request,
            _("Mailtext und Anhänge gespeichert. Bitte jetzt freigeben.")
            if files
            else _("Mailtext gespeichert. Bitte jetzt freigeben."),
        )
    elif proposal.status == Proposal.Status.EXECUTED:
        messages.success(request, _("Freigegeben und ausgeführt."))
    else:
        messages.error(request, _("Freigegeben, aber eine Aktion ist fehlgeschlagen."))
    return _back(request, pk)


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
            if request.POST.get("html"):
                # "Anhängen" inside the mail editor: keep the text the person typed so far.
                proposal = approvals.correct_mail_body(
                    proposal,
                    by_user=request.user,
                    action_index=index,
                    html=request.POST["html"],
                    expected_fingerprint=fingerprint,
                )
                fingerprint = proposal.fingerprint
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
    return _back(request, pk)


@login_required
@require_POST
def proposal_repropose(request, pk: int):
    """A refused proposal (e.g. daily write limit) comes back as a new one to approve."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    if _improvement_handoff(proposal):
        improvement = _improvement_of(proposal)
        if improvement is None:
            raise Http404
        return redirect("web:improvement", pk=improvement.pk)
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
            request,
            _(
                "Sehr wohl, ich analysiere den Fehler. Ist nichts zu tun, schließe ich den "
                "Hinweis selbst ab; sonst kommt der Vorschlag in den Eingang."
            ),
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
