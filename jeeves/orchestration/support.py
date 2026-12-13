"""Support cases: work out a request from a source, research the code, propose issue and answer
(ADR 0057).

1. **Start** (``start``): a click on a source (a mail, an upload, an Outline document) creates a
   ``SupportCase`` and queues the skill ``support-case`` for it. One open case per source; a
   second click leads to the open case.
2. **Apply** (``apply_analysis``): the skill writes nothing. Code copies its result field by
   field (assessment, product, summary, related Agira items, answer draft, issue draft, question
   for the code) and never over an edit the person made after the task was queued.
3. **Refine** (``update``): the person edits the drafts in the app, with or without Claude.
4. **Code research** (``start_research``): optional, by click. The repository comes from rules
   (``targets.github_repo`` for the skill ``support-case``, matched on ``result.product`` or
   ``result.assessment``), never from a model. A task of kind ``research`` runs one read-only
   Agent SDK session (``jeeves.agents.code_research``); its result is stored on the case.
5. **Propose** (``propose_issue``, ``propose_answer``): nothing leaves Jeeves from the case. The
   issue becomes a proposal with one declared action ``create_item`` on the connection
   ``agira`` (project and type from rules, title and text as the person left them); the answer
   becomes a proposal with ``draft_mail`` (mailbox and recipient from the mail itself). Both are
   category C: the person approves them on the proposal page like every other write.

Costs are visible per case: the gateway books every model call with the run's or task's URN.
"""

from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from jeeves.agents import code_research
from jeeves.ai.models import AiCall
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import Connection, MailMessage, Tool
from jeeves.context.models import Source
from jeeves.core.urn import URN, InvalidURN
from jeeves.rules.engine import Facts, decide
from jeeves.skills.models import SkillRun

from .models import SupportCase, Task
from .service import OfferError, finish_task, submit

ISSUE_SKILL = "support-case-issue"
ANSWER_SKILL = "support-case-answer"
AGIRA_CONNECTION = "agira"
AGIRA_TOOL = "create_item"
DRAFT_TOOL = "draft_mail"
RESEARCH_NAME = code_research.SKILL
TITLE_MAX = 200
SUBJECT_MAX = 255
RESEARCH_HEADING = "## Code-Recherche"
EDITABLE = ("answer_text", "issue_title", "issue_description", "code_question", "product")


def skill_name() -> str:
    return settings.JEEVES_SUPPORT_SKILL


def _case_of(urn: str) -> SupportCase | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if parsed.system != "jeeves" or parsed.type != "support" or not parsed.id.isdigit():
        return None
    return SupportCase.objects.filter(pk=int(parsed.id)).first()


def source_title(source_urn: str) -> str | None:
    """Title of a source Jeeves knows, or ``None`` if there is no such source."""
    source = Source.objects.filter(urn=source_urn).first()
    if source is not None:
        return source.title or source_urn
    if source_urn.startswith("jeeves:mail:"):
        mail = _mail_of(source_urn)
        return (mail.subject or source_urn) if mail else None
    return None


def open_case_for(source_urn: str) -> SupportCase | None:
    return (
        SupportCase.objects.filter(source_urn=source_urn, status__in=SupportCase.OPEN)
        .order_by("-created_at")
        .first()
    )


def start(source_urn: str, *, by_user) -> SupportCase:
    """Start working out a source. Returns the open case if there already is one."""
    if not skill_name():
        raise OfferError("Support-Fälle sind ausgeschaltet.", reason="disabled")
    source_urn = (source_urn or "").strip()
    try:
        URN.parse(source_urn)
    except InvalidURN as exc:
        raise OfferError("Unbekannte Quelle.", reason="invalid_source") from exc
    title = source_title(source_urn)
    if title is None:
        raise OfferError("Diese Quelle kennt Jeeves nicht.", reason="unknown_source")
    with transaction.atomic():
        # Lock existing cases of this source so two quick clicks start one case.
        list(SupportCase.objects.select_for_update().filter(source_urn=source_urn))
        existing = open_case_for(source_urn)
        if existing is not None:
            return existing
        case = SupportCase.objects.create(
            source_urn=source_urn,
            source_title=title[:300],
            on_behalf_of=by_user,
        )
        _analyse(case, by_user=by_user)
        audit.record(
            action="orchestration.support_case_started",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=case.urn,
            details={"source": source_urn},
        )
    return case


def _analyse(case: SupportCase, *, by_user) -> Task:
    task = submit(
        Task.Kind.SKILL,
        skill_name(),
        {"source_urn": case.source_urn, "title": case.source_title[:300]},
        on_behalf_of=by_user,
        origin=Task.Origin.USER,
        origin_urn=str(case.urn),
        followup=Task.Followup.SUPPORT_CASE,
    )
    SupportCase.objects.filter(pk=case.pk).update(
        status=SupportCase.Status.ANALYSING, error_type="", analysis_task_urn=str(task.urn)
    )
    return task


def reanalyse(case: SupportCase, *, by_user) -> Task:
    """Work the source out again (e.g. after a missing rule or a failed run). Edits stay."""
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if not case.is_open or case.status == SupportCase.Status.ANALYSING:
            raise OfferError("Der Fall wird gerade ausgearbeitet.", reason="busy")
        return _analyse(case, by_user=by_user)


def _text(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def apply_analysis(task: Task, run: SkillRun | None) -> bool:
    """Copy the skill's result into the case, field by field (code writes, not the model).

    Fields the person edited after the task was queued keep the person's text.
    """
    with transaction.atomic():
        case = _case_of(task.origin_urn)
        if case is None:
            return False
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        result = run.result if run is not None else None
        if run is None or run.status != SkillRun.Status.OK or not isinstance(result, dict):
            case.status = SupportCase.Status.FAILED
            case.error_type = _failure(run)
            case.save(update_fields=["status", "error_type", "updated_at"])
            return False
        edited = case.edited_at is not None and case.edited_at > task.created_at
        assessment = result.get("assessment")
        case.assessment = assessment if assessment in SupportCase.Assessment.values else ""
        case.summary = _text(result.get("summary"), 4000)
        case.related = _text(result.get("related"), 4000)
        if not edited or not case.product:
            case.product = _text(result.get("product"), 100)
        if not edited:
            case.answer_text = _text(result.get("answer"), 8000)
            case.issue_title = _text(result.get("issue_title"), TITLE_MAX)
            case.issue_description = _text(result.get("issue_description"), 16000)
            # The question stays editable either way; ``needs_code_research`` only says whether
            # the model recommends the research (shown as a hint, the click stays the person's).
            case.code_question = _text(result.get("code_question"), code_research.QUESTION_MAX)
        case.research_recommended = result.get("needs_code_research") is True
        case.status = (
            SupportCase.Status.READY if case.status != SupportCase.Status.CLOSED else case.status
        )
        case.error_type = ""
        case.analysed_at = timezone.now()
        case.save()
        audit.record(
            action="orchestration.support_case_analysed",
            on_behalf_of=case.on_behalf_of,
            object_urn=case.urn,
            skill=f"skill:{run.skill}",
            details={"run": str(run.urn), "kept_edits": edited},
        )
    return True


def _failure(run) -> str:
    if run is None:
        return "timeout"
    if run.status == SkillRun.Status.UNCLEAR:
        return "unclear"
    return (run.error_type or run.status or "error")[:100]


def update(case: SupportCase, *, by_user, **fields) -> SupportCase:
    """The person's edit of the drafts. Marks the case as edited so a later analysis keeps it."""
    unknown = set(fields) - set(EDITABLE)
    if unknown:
        raise ValueError(f"Not editable: {sorted(unknown)}")
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if case.status == SupportCase.Status.CLOSED:
            raise OfferError("Der Fall ist abgeschlossen.", reason="closed")
        limits = {
            "answer_text": 8000,
            "issue_title": TITLE_MAX,
            "issue_description": 16000,
            "code_question": code_research.QUESTION_MAX,
            "product": 100,
        }
        for name, value in fields.items():
            setattr(case, name, (value or "").strip()[: limits[name]])
        case.edited_at = timezone.now()
        case.save()
        audit.record(
            action="orchestration.support_case_edited",
            on_behalf_of=case.on_behalf_of,
            actor_user=by_user,
            object_urn=case.urn,
            details={"fields": sorted(fields)},
        )
    return case


def close(case: SupportCase, *, by_user) -> SupportCase:
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        case.status = SupportCase.Status.CLOSED
        case.save(update_fields=["status", "updated_at"])
        audit.record(
            action="orchestration.support_case_closed",
            on_behalf_of=case.on_behalf_of,
            actor_user=by_user,
            object_urn=case.urn,
        )
    return case


# Rules: the only place targets come from


def targets(case: SupportCase) -> dict:
    """Targets the rules give this case (``agira_project``, ``agira_type``, ``github_repo``,
    optionally ``github_ref``). Conditions may read the case's product and assessment."""
    facts = Facts(
        skill=skill_name(),
        status="ok",
        inputs={"source_urn": case.source_urn, "title": case.source_title},
        result={"product": case.product, "assessment": case.assessment},
        confidence=None,
    )
    return decide(facts, default_category="C").targets


def _int_target(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def missing_rule(case: SupportCase) -> list[str]:
    """Targets a rule still has to provide for the buttons of this case (for the hint)."""
    found = targets(case)
    missing = []
    if not code_research.valid_repo(found.get("github_repo")):
        missing.append("github_repo")
    if _int_target(found.get("agira_project")) is None:
        missing.append("agira_project")
    if _int_target(found.get("agira_type")) is None:
        missing.append("agira_type")
    return missing


# Code research


def research_task(case: SupportCase) -> Task | None:
    if not case.research_task_urn:
        return None
    try:
        task_id = URN.parse(case.research_task_urn).id
    except InvalidURN:
        return None
    return Task.objects.filter(pk=int(task_id)).first() if task_id.isdigit() else None


def start_research(case: SupportCase, *, by_user) -> Task:
    """Queue one read-only code research for the case's question in the repository the rules
    name. Raises ``OfferError`` if it cannot start."""
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if not case.is_open or case.status == SupportCase.Status.ANALYSING:
            raise OfferError("Der Fall ist nicht bereit.", reason="not_ready")
        if not case.code_question.strip():
            raise OfferError("Es fehlt die Frage an den Code.", reason="no_question")
        running = research_task(case)
        if running is not None and running.status in Task.OPEN:
            raise OfferError("Die Code-Recherche läuft schon.", reason="already_running")
        found = targets(case)
        repo, ref = found.get("github_repo"), found.get("github_ref") or ""
        if not code_research.valid_repo(repo) or not code_research.valid_ref(ref):
            raise OfferError(
                "Keine Regel nennt das Repository für dieses Produkt.", reason="missing_rule"
            )
        if not code_research.is_configured():
            raise OfferError(
                "Code-Recherche ist nicht eingerichtet (GitHub-Verbindung oder API-Schlüssel).",
                reason="not_configured",
            )
        inputs = {"case_urn": str(case.urn), "repo": repo}
        if ref:
            inputs["ref"] = ref
        task = submit(
            Task.Kind.RESEARCH,
            RESEARCH_NAME,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(case.urn),
        )
        case.research = SupportCase.Research.RUNNING
        case.research_repo = repo
        case.research_error = ""
        case.research_task_urn = str(task.urn)
        case.save()
    return task


def case_text(case: SupportCase) -> str:
    """What the research gets to know about the case: the person's current drafts."""
    parts = [f"Quelle: {case.source_title}", f"Produkt: {case.product or '–'}"]
    if case.summary:
        parts.append(f"Zusammenfassung:\n{case.summary}")
    if case.issue_description:
        parts.append(f"Issue-Entwurf:\n{case.issue_description}")
    return "\n\n".join(parts)


def run_research(task: Task) -> None:
    """Job body of a research task: one session, its result stored on the case."""
    case = _case_of(task.origin_urn)
    repo = task.inputs.get("repo")
    if case is None:
        finish_task(task, status=Task.Status.FAILED, error_type="no_case")
        return
    outcome = code_research.research(
        repo=repo,
        ref=task.inputs.get("ref") or "",
        question=case.code_question,
        case_text=case_text(case),
        run_urn=task.urn,
        on_behalf_of=task.on_behalf_of,
    )
    apply_research(task, outcome)


def apply_research(task: Task, outcome) -> None:
    with transaction.atomic():
        case = _case_of(task.origin_urn)
        if case is not None:
            case = SupportCase.objects.select_for_update().get(pk=case.pk)
            if case.research_task_urn == str(task.urn):
                case.research = {
                    "ok": SupportCase.Research.DONE,
                    "unclear": SupportCase.Research.UNCLEAR,
                }.get(outcome.status, SupportCase.Research.FAILED)
                case.research_result = outcome.result or {}
                case.research_error = outcome.error_type
                case.save()
        failed = outcome.status == "error"
        finish_task(
            task,
            status=Task.Status.FAILED if failed else Task.Status.DONE,
            result_status=outcome.status,
            error_type=outcome.error_type if failed else "",
        )


def research_interrupted(task: Task, error_type: str) -> None:
    """A research job that timed out or was lost: the case shows it as failed."""
    SupportCase.objects.filter(
        research_task_urn=str(task.urn), research=SupportCase.Research.RUNNING
    ).update(research=SupportCase.Research.FAILED, research_error=error_type)


def research_markdown(result: dict) -> str:
    """The research result as a Markdown section for the issue (code, not a model, writes it)."""
    if not result:
        return ""
    lines = [RESEARCH_HEADING, ""]
    if result.get("answer"):
        lines += [result["answer"], ""]
    if result.get("cause"):
        lines += ["**Ursache (Hypothese):** " + result["cause"], ""]
    locations = result.get("locations") or []
    if locations:
        lines.append("**Stellen im Code:**")
        lines += [f"- `{loc['path']}` {loc['lines']}: {loc['note']}" for loc in locations]
        lines.append("")
    if result.get("fix_idea"):
        lines += ["**Lösungsvorschlag:** " + result["fix_idea"], ""]
    if result.get("confidence"):
        lines.append(f"Konfidenz: {result['confidence']}")
    return "\n".join(lines).strip()


def take_research_into_issue(case: SupportCase, *, by_user) -> SupportCase:
    """Append the research result to the issue draft, once (the person can edit it after)."""
    section = research_markdown(case.research_result)
    if not section:
        raise OfferError("Es gibt kein Ergebnis der Code-Recherche.", reason="no_result")
    if RESEARCH_HEADING in case.issue_description:
        raise OfferError("Das Ergebnis steht schon im Issue-Entwurf.", reason="already_taken")
    text = f"{case.issue_description.rstrip()}\n\n{section}".strip()
    return update(case, by_user=by_user, issue_description=text)


# Proposals: the only way anything leaves Jeeves from a case


def _tool(connection_slug: str, name: str) -> Tool | None:
    return Tool.objects.filter(connection__slug=connection_slug, name=name).first()


def _proposal_of(urn: str) -> Proposal | None:
    if not urn:
        return None
    try:
        proposal_id = URN.parse(urn).id
    except InvalidURN:
        return None
    return Proposal.objects.filter(pk=int(proposal_id)).first() if proposal_id.isdigit() else None


def issue_proposal(case: SupportCase) -> Proposal | None:
    return _proposal_of(case.issue_proposal_urn)


def answer_proposal(case: SupportCase) -> Proposal | None:
    return _proposal_of(case.answer_proposal_urn)


def _still_open(proposal: Proposal | None) -> bool:
    return proposal is not None and proposal.status in Proposal.OPEN


def propose_issue(case: SupportCase, *, by_user) -> Proposal:
    """Propose the Agira issue as the person left it. Project and type come from rules."""
    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if case.status != SupportCase.Status.READY:
            raise OfferError("Der Fall ist nicht bereit.", reason="not_ready")
        if not case.issue_title.strip():
            raise OfferError("Das Issue braucht einen Titel.", reason="no_title")
        if _still_open(issue_proposal(case)):
            raise OfferError("Das Issue ist schon vorgeschlagen.", reason="already_proposed")
        found = targets(case)
        project, item_type = (
            _int_target(found.get("agira_project")),
            _int_target(found.get("agira_type")),
        )
        if project is None or item_type is None:
            raise OfferError(
                "Keine Regel nennt Agira-Projekt und -Typ für dieses Produkt.",
                reason="missing_rule",
            )
        tool = _tool(AGIRA_CONNECTION, AGIRA_TOOL)
        if tool is None:
            raise OfferError("Agira create_item ist nicht im Katalog.", reason="unknown_tool")
        arguments = {
            "project_id": project,
            "type_id": item_type,
            "title": case.issue_title.strip()[:TITLE_MAX],
            "description": case.issue_description.strip(),
        }
        action = {
            "name": "create_issue",
            "connection": AGIRA_CONNECTION,
            "tool": AGIRA_TOOL,
            "arguments": arguments,
            "target_args": sorted(set(tool.target_args or []) & set(arguments)),
        }
        proposal = approvals.create(
            skill=ISSUE_SKILL,
            run_urn=str(case.urn),
            category="C",
            title=f"Issue anlegen: {arguments['title']}",
            actions=[action],
            on_behalf_of=case.on_behalf_of,
            summary=f"Aus dem Support-Fall zu „{case.source_title}“ (Agira-Projekt {project}).",
        )
        case.issue_proposal_urn = str(proposal.urn)
        case.save(update_fields=["issue_proposal_urn", "updated_at"])
    return proposal


def _mail_of(urn: str) -> MailMessage | None:
    mail_id = str(urn).removeprefix("jeeves:mail:")
    if not mail_id.isdigit():
        return None
    return MailMessage.objects.select_related("mailbox__connection").filter(pk=int(mail_id)).first()


def reply_subject(subject: str) -> str:
    subject = " ".join((subject or "").split())
    if not subject.lower().startswith(("re:", "aw:")):
        subject = f"Re: {subject}" if subject else "Re: Ihre Anfrage"
    return subject[:SUBJECT_MAX]


def propose_answer(case: SupportCase, *, by_user) -> Proposal:
    """Propose the answer as an Outlook draft to the sender of the mail, from the mailbox the
    mail arrived in. Recipient and mailbox come from the mail, never from a model."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    with transaction.atomic():
        case = SupportCase.objects.select_for_update().get(pk=case.pk)
        if case.status != SupportCase.Status.READY:
            raise OfferError("Der Fall ist nicht bereit.", reason="not_ready")
        if not case.is_mail:
            raise OfferError("Nur eine Mail lässt sich beantworten.", reason="not_mail")
        if not case.answer_text.strip():
            raise OfferError("Der Antwortentwurf ist leer.", reason="no_answer")
        if _still_open(answer_proposal(case)):
            raise OfferError("Die Antwort ist schon vorgeschlagen.", reason="already_proposed")
        mail = _mail_of(case.source_urn)
        if mail is None:
            raise OfferError("Die Mail gibt es nicht mehr.", reason="unknown_source")
        try:
            validate_email(mail.sender)
        except ValidationError as exc:
            raise OfferError("Die Mail hat keinen lesbaren Absender.", reason="no_sender") from exc
        mailbox = mail.mailbox
        connection = mailbox.connection
        if connection.kind != Connection.Kind.M365 or _tool(connection.slug, DRAFT_TOOL) is None:
            raise OfferError(
                "Entwürfe sind für dieses Postfach nicht eingerichtet.", reason="unknown_tool"
            )
        arguments = {
            "mailbox_urn": str(mailbox.urn),
            "to": mail.sender,
            "subject": reply_subject(mail.subject),
            "text": case.answer_text.strip(),
        }
        action = {
            "name": "save_draft",
            "connection": connection.slug,
            "tool": DRAFT_TOOL,
            "arguments": arguments,
            "target_args": ["mailbox_urn", "to"],
        }
        proposal = approvals.create(
            skill=ANSWER_SKILL,
            run_urn=str(case.urn),
            category="C",
            title=f"Antwort als Entwurf an {mail.sender}",
            actions=[action],
            on_behalf_of=case.on_behalf_of,
            summary=f"Antwort auf „{mail.subject}“, als Entwurf in {mailbox.address}.",
        )
        case.answer_proposal_urn = str(proposal.urn)
        case.save(update_fields=["answer_proposal_urn", "updated_at"])
    return proposal


# Costs


def costs(case: SupportCase) -> dict:
    """Booked model costs of the case: its analysis runs and its research tasks."""
    run_urns = [
        str(urn)
        for urn in SkillRun.objects.filter(
            task_urn__in=_task_urns(case, Task.Kind.SKILL)
        ).values_list("pk", flat=True)
    ]
    analysis = AiCall.objects.filter(run_urn__in=[f"jeeves:run:{pk}" for pk in run_urns]).aggregate(
        s=Sum("cost_eur")
    )["s"] or Decimal(0)
    research = AiCall.objects.filter(run_urn__in=_task_urns(case, Task.Kind.RESEARCH)).aggregate(
        s=Sum("cost_eur")
    )["s"] or Decimal(0)
    return {"analysis": analysis, "research": research, "total": analysis + research}


def _task_urns(case: SupportCase, kind: str) -> list[str]:
    return [
        f"jeeves:task:{pk}"
        for pk in Task.objects.filter(origin_urn=str(case.urn), kind=kind).values_list(
            "pk", flat=True
        )
    ]
