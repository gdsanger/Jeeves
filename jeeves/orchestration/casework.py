"""Cases worked to their end by the case worker (ADR 0101).

A run that ends unclear about a mail or a file no longer just lies there: the agent
``case-worker`` takes the case over, forms hypotheses, tests them with skills and the context
and either proposes the solution or hands the case back with what it tried (its case file).

Only this module starts it:

- **by itself** when a skill or agent run about a mail or file ends unclear
  (``JEEVES_CASE_AUTOSTART``). The task is autonomous: held while paused, like every other.
  Never for the case worker's own runs, for helper runs (ranking, reading a scan, the Studio …)
  for a Sentry analysis (it has its own way, ADR 0040) or for a skill the person picked for a
  file themselves (ADR 0144), and at most once per proposal;
- **by a click** on "Bis zur Lösung bearbeiten" under "Wie weiter?" (ADR 0075), with the
  person's optional hint;
- **by a click** on "Bis zur Lösung bearbeiten" on an open todo (ADR 0104): the todo is the
  case. The person may pick a mailbox and the one recipient a mail may go to; the recipients
  offered to pick from are found by code (names in the todo matched against known
  correspondents), the click is the person's choice. Never started by itself;
- **by "Neuer Fall"** (ADR 0110): Christian types what the case worker should do, gives files
  and context labels, and no mail, file or todo is needed. Code keeps it as a ``CaseBrief``
  (``jeeves:case:<id>``), the case's subject; its files are stored and indexed the usual way.
  The case worker gets the text as instructions, never as a target.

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
import re
import unicodedata

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from jeeves.agents import casework as agent_casework
from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections.models import Mailbox, MailMessage, SentMail
from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.models import SkillRun, WebSource
from jeeves.storage import service as storage
from jeeves.storage.models import Upload

from . import sentry, service, todos, unclear
from .models import CaseBrief, Task, Todo
from .service import OfferError, agent_run_of, submit

CASE_AGENT = "case-worker"
SUBJECT_TYPES = ("mail", "upload")
TODO_TEXT_MAX = 4000
RECIPIENTS_MAX = 6
NAME_MIN = 3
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
    if task.chosen:
        return None  # the person decided what happens; no agent looks for another way (ADR 0144)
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
# A todo as the case (ADR 0104)


def _fold(text: str) -> str:
    text = text.lower().replace("ß", "ss")
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        text = text.replace(umlaut, plain)
    return "".join(c for c in unicodedata.normalize("NFKD", text) if c.isascii())


def _names(text: str) -> set[str]:
    """Capitalised words of the todo (names are capitalised; so are German nouns, which only
    widens the offer, never decides anything)."""
    return {
        _fold(word)
        for word in re.findall(r"\b[A-ZÄÖÜ][a-zäöüß]+\b", text or "")
        if len(word) >= NAME_MIN
    }


def _parts(address: str, name: str = "") -> set[str]:
    local = address.split("@", 1)[0]
    return {_fold(p) for p in re.split(r"[._+\-\s]+", f"{local} {name}") if len(p) >= NAME_MIN}


def recipient_candidates(todo: Todo) -> list[dict]:
    """Addresses a mail about this todo might go to, for the person to pick from."""
    return address_candidates(f"{todo.title}\n{todo.text}\n{todo.description}")


def address_candidates(text: str) -> list[dict]:
    """Known correspondents a capitalised word of ``text`` names.

    Found by code, never by a model: a capitalised word of the text
    that is part of a known correspondent's address or name, from received and sent mail. Own
    mailboxes are left out. Only an offer: the recipient is what the person picks.
    """
    names = _names(text)
    if not names:
        return []
    own = {a.lower() for a in Mailbox.objects.values_list("address", flat=True)}
    found: dict[str, dict] = {}
    for address, name in (
        SentMail.objects.exclude(recipient="")
        .values_list("recipient", "recipient_name")
        .order_by("-pk")[:2000]
    ):
        key = address.strip().lower()
        if key in own or not (_parts(key, name) & names):
            continue
        entry = found.setdefault(key, {"address": key, "name": "", "count": 0})
        entry["count"] += 1
        entry["name"] = entry["name"] or " ".join((name or "").split())[:200]
    for (sender,) in (
        MailMessage.objects.exclude(sender="").values_list("sender").order_by("-pk")[:2000]
    ):
        key = sender.strip().lower()
        if key in own or not (_parts(key) & names):
            continue
        entry = found.setdefault(key, {"address": key, "name": "", "count": 0})
        entry["count"] += 1
    ranked = sorted(found.values(), key=lambda e: (-e["count"], e["address"]))
    return [{"address": e["address"], "name": e["name"]} for e in ranked[:RECIPIENTS_MAX]]


def todo_case_task(todo: Todo) -> Task | None:
    """The latest case worker task started for this todo."""
    return (
        Task.objects.filter(kind=Task.Kind.AGENT, name=CASE_AGENT, origin_urn=str(todo.urn))
        .order_by("-created_at")
        .first()
    )


def todo_case_run(todo: Todo) -> AgentRun | None:
    task = todo_case_task(todo)
    return agent_run_of(task) if task is not None else None


def case_proposals(run: AgentRun | None) -> list[Proposal]:
    """What a case put in front of the person: its own proposal and its step proposals."""
    if run is None:
        return []
    found = list(run.step_proposals().order_by("created_at", "pk"))
    pk = _pk(run.proposal_urn) if run.proposal_urn else None
    own = Proposal.objects.filter(pk=pk).first() if pk is not None else None
    return ([own] if own is not None else []) + [p for p in found if p != own]


def todo_offered(todo: Todo) -> bool:
    """ "Bis zur Lösung bearbeiten" on a todo: open, and no case running for it."""
    if not todo.is_open:
        return False
    task = todo_case_task(todo)
    return task is None or task.status not in Task.OPEN


def todo_case_inputs(
    todo: Todo,
    *,
    hint: str = "",
    mailbox: Mailbox | None = None,
    to: str = "",
    to_name: str = "",
) -> dict:
    """The case worker's inputs for a todo, built by code. Mailbox and recipient are the
    person's pick and the only targets a mail of the case can have."""
    inputs: dict = {
        "subject_urn": str(todo.urn),
        "todo_urn": str(todo.urn),
        "title": _short(todo.title, 200),
        "text": str(todo.text or "")[:TODO_TEXT_MAX],
    }
    if todo.product:
        inputs["product"] = _short(todo.product, 100)
    matter = context_matters.matters_with(str(todo.urn), open_only=True).first()
    contexts = []
    if matter is not None:
        inputs["matter_urn"] = str(matter.urn)
        contexts = [str(c)[:100] for c in (matter.contexts or [])][:20]
    if contexts:
        inputs["contexts"] = contexts
    to = (to or "").strip().lower()
    if to:
        try:
            validate_email(to)
        except ValidationError as exc:
            raise OfferError("Die Empfängeradresse ist ungültig.", reason="recipient") from exc
        if mailbox is None:
            raise OfferError("Für eine Mail fehlt das Postfach.", reason="mailbox")
        inputs["to"] = to[:320]
        if (to_name or "").strip():
            inputs["to_name"] = _short(to_name, 200)
    if mailbox is not None:
        if mailbox not in todos.reminder_mailboxes():
            raise OfferError("Das Postfach ist nicht verfügbar.", reason="mailbox")
        inputs["mailbox_urn"] = str(mailbox.urn)
    hint = (hint or "").strip()[:HINT_MAX]
    if hint:
        inputs["hint"] = hint
    return inputs


def start_todo(
    todo: Todo,
    *,
    by_user,
    hint: str = "",
    mailbox: Mailbox | None = None,
    to: str = "",
    to_name: str = "",
) -> Task:
    """A person's click on a todo: work it to its end (ADR 0104)."""
    if not todo_offered(todo):
        task = todo_case_task(todo)
        if task is not None and task.status in Task.OPEN:
            raise OfferError("Der Fall wird schon bearbeitet.", reason="already_running")
        raise OfferError("Das lässt sich hier nicht bearbeiten.", reason="not_offered")
    inputs = todo_case_inputs(todo, hint=hint, mailbox=mailbox, to=to, to_name=to_name)
    with transaction.atomic():
        return submit(
            Task.Kind.AGENT,
            CASE_AGENT,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(todo.urn),
            contexts=inputs.get("contexts", []),
        )


# ---------------------------------------------------------------------------
# A case Christian starts himself (ADR 0110)


BRIEF_MAX = 4000
BRIEF_TITLE_MAX = 80
BRIEF_FILES_MAX = 10
BRIEF_LABELS_MAX = 20


def _brief_title(text: str) -> str:
    first = next((line for line in text.splitlines() if line.strip()), "")
    title = _short(first, BRIEF_TITLE_MAX)
    return title if len(_short(first, 1000)) <= BRIEF_TITLE_MAX else title.rstrip() + " …"


def _store_files(files, *, by_user, contexts: list[str], case_urn: str) -> tuple[list, list]:
    """Store and index the person's files the usual way (as on a matter, ADR 0084): no skill
    is offered for them, the case already says what to do. Returns ``(uploads, refused)``."""
    uploads, refused = [], []
    for uploaded in list(files)[:BRIEF_FILES_MAX]:
        name = (getattr(uploaded, "name", "") or "datei").rsplit("/", 1)[-1]
        try:
            upload, created = storage.store(uploaded, uploaded_by=by_user)
        except storage.UploadRejected as exc:
            refused.append((name, exc.reason))
            continue
        urn = str(upload.urn)
        source = Source.objects.filter(urn=urn).first()
        if source is None or source.status != Source.Status.REMOVED:
            service.index_upload(upload)
        if created:
            service.accept_event(
                source="upload",
                external_id=f"{upload.sha256}:{timezone.now().isoformat()}",
                type="upload.received",
                on_behalf_of=by_user,
                object_urn=urn,
                payload={
                    "filename": upload.original_name,
                    "content_type": upload.content_type,
                    "case": case_urn,
                },
                contexts=contexts,
            )
        if all(u["urn"] != urn for u in uploads):
            uploads.append({"urn": urn, "name": _short(upload.original_name, 255) or "datei"})
    return uploads, refused


def brief_inputs(brief: CaseBrief) -> dict:
    """The case worker's inputs for a case Christian started, built by code."""
    inputs: dict = {
        "subject_urn": str(brief.urn),
        "case_urn": str(brief.urn),
        "title": _short(brief.title, 200),
        "text": str(brief.text or "")[:BRIEF_MAX],
    }
    if brief.uploads:
        inputs["attachments"] = [
            {"urn": u["urn"], "name": _short(u.get("name"), 255)}
            for u in brief.uploads[:BRIEF_FILES_MAX]
        ]
    if brief.contexts:
        inputs["contexts"] = [str(c)[:100] for c in brief.contexts][:BRIEF_LABELS_MAX]
    return inputs


def start_brief(text: str, *, by_user, files=(), contexts=()) -> tuple[CaseBrief, list]:
    """ "Neuer Fall": keep the person's instructions, store their files and hand it to the case
    worker. Returns the case and the files that were refused as ``(name, reason)``."""
    text = (text or "").strip()
    if not text:
        raise OfferError("Was soll der Fallbearbeiter tun?", reason="empty")
    if len(text) > BRIEF_MAX:
        raise OfferError("Der Auftrag ist zu lang.", reason="too_long")
    labels = list(dict.fromkeys(_short(c, 100) for c in contexts if _short(c, 100)))
    labels = labels[:BRIEF_LABELS_MAX]
    with transaction.atomic():
        brief = CaseBrief.objects.create(
            on_behalf_of=by_user, title=_brief_title(text), text=text, contexts=labels
        )
        uploads, refused = _store_files(
            files, by_user=by_user, contexts=labels, case_urn=str(brief.urn)
        )
        brief.uploads = uploads
        task = submit(
            Task.Kind.AGENT,
            CASE_AGENT,
            brief_inputs(brief),
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(brief.urn),
            contexts=labels,
        )
        brief.task_urn = str(task.urn)
        brief.save(update_fields=["uploads", "task_urn"])
    return brief, refused


def label_choices() -> list[str]:
    """Context labels to pick from for a new case: those in the index and the mailboxes'."""
    labels = set(context.facets()["contexts"])
    for value in Mailbox.objects.values_list("contexts", flat=True):
        labels.update(v for v in value or [] if isinstance(v, str))
    return sorted(labels)


def brief_task(brief: CaseBrief) -> Task | None:
    return (
        Task.objects.filter(kind=Task.Kind.AGENT, name=CASE_AGENT, origin_urn=str(brief.urn))
        .order_by("-created_at")
        .first()
    )


def brief_run(brief: CaseBrief) -> AgentRun | None:
    task = brief_task(brief)
    return agent_run_of(task) if task is not None else None


def briefs(user, limit: int = 50) -> list[dict]:
    """The cases Christian started, newest first, with their state."""
    rows = []
    for brief in CaseBrief.objects.filter(on_behalf_of=user)[:limit]:
        task = brief_task(brief)
        run = agent_run_of(task) if task is not None else None
        rows.append(
            {
                "brief": brief,
                "running": task is not None and task.status in Task.OPEN,
                "outcome": run.get_outcome_display() if run is not None and run.outcome else "",
            }
        )
    return rows


# ---------------------------------------------------------------------------
# The case file as the app shows it (read only)


STEP_KINDS = {
    "search": _("Kontext durchsucht"),
    "read": _("Quelle gelesen"),
    "skill": _("Skill ausgeführt"),
    "tool": _("Nachgeschlagen"),
    "research": _("Code durchsucht"),
    "web": _("Im Web gesucht"),
    "text": _("Text entworfen"),
}
# The skill whose text the case file offers to copy (ADR 0111).
TEXT_SKILL = "draft-text"
TEXT_MAX = 10_000
STEP_ERRORS = {
    "archive_failed": _("Die Datei ließ sich nicht archivieren."),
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
    "web_limit": _("Die Websuchen für diesen Fall sind aufgebraucht."),
    "interrupted": _("Abgebrochen, wird nicht wiederholt."),
    "timeout": _("Zeitüberschreitung."),
}
ERRORS = {
    "attempt_limit": _("Versuche aufgebraucht"),
    "stalled": _("Zwei Versuche ohne neuen Befund"),
    "cost_limit": _("Kostengrenze erreicht"),
    "timeout": _("Zeitüberschreitung"),
    "cancelled": _("Abgebrochen"),
    "step_failed": _("Programmfehler"),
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
    elif kind == "skill" and step.get("skill") == TEXT_SKILL:
        kind = "text"
        inputs = step.get("inputs") if isinstance(step.get("inputs"), dict) else {}
        what = str(inputs.get("purpose", ""))[:300]
    elif agent_casework.is_web_round(step):
        kind = "web"
        inputs = step.get("inputs") if isinstance(step.get("inputs"), dict) else {}
        queries = [q for q in inputs.get("queries") or [] if isinstance(q, str)]
        what = "; ".join(queries) or str(inputs.get("question", ""))[:300]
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
        "web_pages": web_pages(run),
        "texts": texts(run),
    }


def texts(run: AgentRun) -> list[dict]:
    """Texts the case wrote for the person to copy (``draft-text``, ADR 0111), newest first.
    Model text: the template shows it escaped, in a read-only field."""
    found = []
    for step in run.steps or []:
        if not isinstance(step, dict) or step.get("skill") != TEXT_SKILL:
            continue
        result = step.get("result")
        if step.get("status") != "ok" or not isinstance(result, dict):
            continue
        text = str(result.get("text") or "")[:TEXT_MAX]
        if not text.strip():
            continue
        found.append(
            {
                "number": int(step.get("index", 0)) + 1,
                "title": str(result.get("title") or "")[:200],
                "where": str(result.get("where") or "")[:300],
                "subject": str(result.get("subject") or "")[:255],
                "text": text,
            }
        )
    return list(reversed(found))


def web_pages(run: AgentRun) -> list[WebSource]:
    """The web pages the case's own research rounds read (ADR 0109), from the task's ledger:
    the person sees where a finding came from. Only https addresses become links."""
    if not run.task_urn:
        return []
    pages = WebSource.objects.filter(task_urn=run.task_urn, status=WebSource.Status.READ)
    return [
        page
        for page in pages.order_by("read_round", "round", "rank", "pk")
        if page.url.startswith("https://")
    ]
