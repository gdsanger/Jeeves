"""Cases worked to their end by the case worker (ADR 0101).

A run that ends unclear about a mail or a file no longer just lies there: the agent
``case-worker`` takes the case over, forms hypotheses, tests them with skills and the context
and either proposes the solution or hands the case back with what it tried (its case file).

Only this module starts it:

- **by itself** when a skill or agent run about a mail or file ends unclear
  (``JEEVES_CASE_AUTOSTART``). The task is autonomous: held while paused, like every other.
  Never for the case worker's own runs, for helper runs (ranking, reading a scan, the Studio …)
  or for a Sentry analysis (it has its own way, ADR 0040), and at most once per proposal;
- **by a click** on "Bis zur Lösung bearbeiten" under "Wie weiter?" (ADR 0075), with the
  person's optional hint.

Its inputs are built by code from the unclear proposal: the mail or file, the mail's
attachments, what the first run made of it. The mail and the files it names are the case
worker's trusted inputs, so every target its skills use still comes from the task, never from
its model (ADR 0025).

When the case ends, the unclear proposal it started from is folded into the proposal that now
carries the case: the case's own proposal (unclear, a person closes it) or, for a solved case,
its latest step proposal. Nothing is closed as "Erledigt" by code.
"""

from __future__ import annotations

import json

from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from jeeves.agents import casework as agent_casework
from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections.models import MailMessage
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload

from . import sentry, unclear
from .models import Task
from .service import OfferError, agent_run_of, submit

CASE_AGENT = "case-worker"
SUBJECT_TYPES = ("mail", "upload")
HINT_MAX = 1000
TEXT_MAX = 2000


def _short(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _pk(urn: str) -> int | None:
    try:
        parsed = URN.parse(urn)
    except InvalidURN:
        return None
    return int(parsed.id) if parsed.id.isdigit() else None


def is_case_proposal(proposal: Proposal) -> bool:
    """A proposal the case worker itself made, as a whole or in one of its steps."""
    if proposal.skill == f"agent:{CASE_AGENT}":
        return True
    run = unclear.skill_run(proposal)
    if run is None or not run.source_urn.startswith("jeeves:agentstep:"):
        return False
    agent_pk = run.source_urn.removeprefix("jeeves:agentstep:").split("-", 1)[0]
    return AgentRun.objects.filter(pk=agent_pk, agent=CASE_AGENT).exists() if agent_pk else False


def _trigger(proposal: Proposal) -> dict:
    skill_run = unclear.skill_run(proposal)
    agent_run = None if skill_run is not None else unclear.agent_run(proposal)
    name = skill_run.skill if skill_run else (agent_run.agent if agent_run else proposal.skill)
    reasoning = skill_run.reasoning if skill_run else (agent_run.summary if agent_run else "")
    return {
        "name": _short(name, 100),
        "title": _short(proposal.title, 500),
        "summary": _short(proposal.summary, TEXT_MAX),
        "reasoning": _short(reasoning, TEXT_MAX),
    }


def case_inputs(proposal: Proposal, *, hint: str = "") -> dict | None:
    """The case worker's inputs for an unclear proposal; ``None`` if it is not about a mail or
    a file Jeeves still has."""
    subject = unclear.subject_of(proposal)
    if subject is None:
        return None
    parsed = URN.parse(subject.urn)
    if parsed.type not in SUBJECT_TYPES or not parsed.id.isdigit():
        return None
    inputs: dict = {"subject_urn": subject.urn, "proposal_urn": str(proposal.urn)}
    if parsed.type == "mail":
        mail = MailMessage.objects.select_related("mailbox").filter(pk=int(parsed.id)).first()
        if mail is None:
            return None
        inputs.update(
            mail_urn=str(mail.urn),
            sender=_short(mail.sender, 320),
            subject=_short(mail.subject, 1000),
            mailbox=_short(mail.mailbox.address, 320),
            attachments=[
                {"urn": a["urn"], "name": _short(a.get("name"), 255)}
                for a in (mail.attachments or [])[:50]
                if isinstance(a, dict) and str(a.get("urn", "")).startswith("jeeves:upload:")
            ],
        )
    else:
        upload = Upload.objects.filter(pk=int(parsed.id)).first()
        if upload is None:
            return None
        inputs.update(
            upload_urn=str(upload.urn),
            filename=_short(upload.original_name, 255) or "datei",
            content_type=_short(upload.content_type, 200),
        )
    contexts = [str(c)[:100] for c in (proposal.contexts or [])][:20]
    if contexts:
        inputs["contexts"] = contexts
    inputs["trigger"] = _trigger(proposal)
    hint = (hint or "").strip()[:HINT_MAX]
    if hint:
        inputs["hint"] = hint
    return inputs


def case_task(proposal: Proposal) -> Task | None:
    """The latest case worker task started for this proposal."""
    return (
        Task.objects.filter(kind=Task.Kind.AGENT, name=CASE_AGENT, origin_urn=str(proposal.urn))
        .order_by("-created_at")
        .first()
    )


def case_run(proposal: Proposal) -> AgentRun | None:
    task = case_task(proposal)
    return agent_run_of(task) if task is not None else None


def offered(proposal: Proposal) -> bool:
    """Whether "Bis zur Lösung bearbeiten" is offered: an open unclear proposal about a mail or
    file, not the case worker's own (its own retry covers that), no Sentry analysis, and no
    case already running for it."""
    if not unclear.is_open(proposal) or sentry.short_id_of(proposal):
        return False
    if is_case_proposal(proposal) or case_inputs(proposal) is None:
        return False
    task = case_task(proposal)
    return task is None or task.status not in Task.OPEN


def start(proposal: Proposal, *, by_user, hint: str = "") -> Task:
    """A person's click: work this case to its end, with their optional hint."""
    if not offered(proposal):
        task = case_task(proposal)
        if task is not None and task.status in Task.OPEN:
            raise OfferError("Der Fall wird schon bearbeitet.", reason="already_running")
        raise OfferError("Das lässt sich hier nicht bearbeiten.", reason="not_offered")
    inputs = case_inputs(proposal, hint=hint)
    with transaction.atomic():
        return submit(
            Task.Kind.AGENT,
            CASE_AGENT,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(proposal.urn),
            contexts=list(proposal.contexts or []),
        )


def _unclear_proposal_of(task: Task, run) -> Proposal | None:
    """The unclear proposal a finished skill or agent task left, if any."""
    urn = getattr(run, "proposal_urn", "") or ""
    pk = _pk(urn)
    if pk is None:
        return None
    return Proposal.objects.filter(pk=pk, status=Proposal.Status.UNCLEAR).first()


def autostart(task: Task, run) -> Task | None:
    """After a skill or agent task ended: start the case worker for its unclear proposal.

    ``None`` if there is nothing to take over. The new task is autonomous (held while paused).
    """
    if not settings.JEEVES_CASE_AUTOSTART:
        return None
    if task.followup or (task.kind == Task.Kind.AGENT and task.name == CASE_AGENT):
        return None
    if getattr(run, "status", "") != "unclear":
        return None
    proposal = _unclear_proposal_of(task, run)
    if proposal is None or case_task(proposal) is not None:
        return None
    if sentry.short_id_of(proposal) or is_case_proposal(proposal):
        return None
    inputs = case_inputs(proposal)
    if inputs is None:
        return None
    return submit(
        Task.Kind.AGENT,
        CASE_AGENT,
        inputs,
        on_behalf_of=task.on_behalf_of,
        origin=Task.Origin.EVENT,
        origin_urn=str(proposal.urn),
        contexts=list(proposal.contexts or []),
    )


def carrier(run: AgentRun) -> Proposal | None:
    """The proposal that now carries the case: its own, else its latest step proposal."""
    pk = _pk(run.proposal_urn) if run.proposal_urn else None
    if pk is not None:
        own = Proposal.objects.filter(pk=pk).first()
        if own is not None:
            return own
    return run.step_proposals().order_by("-created_at", "-pk").first()


def finished(task: Task, run: AgentRun) -> int:
    """The case worker is done: fold the unclear proposal it started from into the proposal
    that carries the case now. Returns how many were folded (0 or 1)."""
    if task.kind != Task.Kind.AGENT or task.name != CASE_AGENT:
        return 0
    pk = _pk(str((task.inputs or {}).get("proposal_urn", "")))
    into = carrier(run)
    if pk is None or into is None:
        return 0
    return approvals.fold(Proposal.objects.filter(pk=pk), into=into)


# ---------------------------------------------------------------------------
# The case file as the app shows it (read only)


STEP_KINDS = {
    "search": _("Kontext durchsucht"),
    "read": _("Quelle gelesen"),
    "skill": _("Skill ausgeführt"),
    "tool": _("Nachgeschlagen"),
    "research": _("Code durchsucht"),
}
STEP_ERRORS = {
    "missing_rule_target": _(
        "Keine Regel legt das Ziel fest (z. B. das Agira-Projekt für dieses Produkt). "
        "Eine Regel für den Skill anlegen, dann klappt es."
    ),
    "tool_not_allowed": _("Dieses Werkzeug darf der Fallbearbeiter nicht nutzen."),
    "arguments_invalid": _("Die Angaben passten nicht zum Werkzeug."),
    "unclassified": _("Das Werkzeug ist noch nicht eingestuft."),
    "connection_disabled": _("Die Verbindung ist abgeschaltet."),
    "needs_login": _("Die Verbindung braucht eine neue Anmeldung."),
    "tool_error": _("Das Werkzeug meldete einen Fehler."),
    "missing_research_rule": _(
        "Keine Support-Regel nennt das Repository für dieses Produkt "
        "(unter Support → Regeln anlegen)."
    ),
    "research_not_configured": _("Code-Recherche ist nicht eingerichtet."),
    "research_limit": _("Nur eine Code-Recherche je Fall."),
    "interrupted": _("Abgebrochen, wird nicht wiederholt."),
    "timeout": _("Zeitüberschreitung."),
}
ERRORS = {
    "attempt_limit": _("Versuche aufgebraucht"),
    "stalled": _("Zwei Versuche ohne neuen Befund"),
    "cost_limit": _("Kostengrenze erreicht"),
    "timeout": _("Zeitüberschreitung"),
    "cancelled": _("Abgebrochen"),
}


def _case_run_by_pk(pk) -> AgentRun | None:
    if pk is None:
        return None
    return AgentRun.objects.filter(pk=pk, agent=CASE_AGENT).first()


def case_file_run(proposal: Proposal) -> AgentRun | None:
    """The case worker run behind a proposal: its own, the one a step proposal came from, or
    the one started for an unclear proposal."""
    urn = proposal.run_urn or ""
    found = None
    if urn.startswith("jeeves:agentrun:"):
        found = _case_run_by_pk(_pk(urn))
    elif urn.startswith("jeeves:run:"):
        skill_run = SkillRun.objects.filter(pk=_pk(urn)).only("source_urn").first()
        source = skill_run.source_urn if skill_run is not None else ""
        if source.startswith("jeeves:agentstep:"):
            head = source.removeprefix("jeeves:agentstep:").split("-", 1)[0]
            found = _case_run_by_pk(int(head) if head.isdigit() else None)
    return found or case_run(proposal)


def _step_view(step: dict) -> dict:
    kind = step.get("kind") or "skill"
    if kind == "search":
        what = step.get("query", "")
    elif kind == "read":
        what = step.get("source_urn", "")
    elif kind == "research":
        what = f"{step.get('product', '')}: {str(step.get('question', ''))[:300]}"
    elif kind == "tool":
        arguments = json.dumps(step.get("arguments") or {}, ensure_ascii=False)
        what = f"{step.get('tool', '')} {arguments}"
    else:
        what = step.get("skill", "")
    return {
        "number": int(step.get("index", 0)) + 1,
        "kind": STEP_KINDS.get(kind, kind),
        "what": what,
        "status": step.get("status") or step.get("state", ""),
        "repeated": step.get("reasoning") == "repeated",
        "reasoning": "" if step.get("reasoning") == "repeated" else step.get("reasoning", ""),
        "finding": step.get("finding", ""),
        "useful": step.get("useful"),
        "error": _step_error(step),
    }


def _step_error(step: dict) -> str:
    if step.get("status") != "error":
        return ""
    result = step.get("result")
    error_type = step.get("error_type") or (
        result.get("error_type", "") if isinstance(result, dict) else ""
    )
    if not error_type:
        return ""
    return str(STEP_ERRORS.get(error_type, error_type))


def case_file(run: AgentRun | None) -> dict | None:
    """What the person sees of a case: hypotheses with their course, each attempt with what it
    showed, the outcome and the attempts used."""
    if run is None:
        return None
    return {
        "run": run,
        "running": run.status == AgentRun.Status.RUNNING,
        "outcome": run.get_outcome_display() if run.outcome else "",
        "outcome_key": run.outcome,
        "stopped_because": ERRORS.get(run.error_type, run.error_type),
        "hypotheses": [h for h in run.hypotheses or [] if isinstance(h, dict)],
        "steps": [_step_view(s) for s in run.steps or [] if isinstance(s, dict)],
        "attempts": len(run.steps or []),
        "limit": agent_casework.attempt_limit(agent_casework.ATTEMPTS_MAX),
    }
