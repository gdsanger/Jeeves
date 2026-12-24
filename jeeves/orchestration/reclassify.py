"""Correct a mail Jeeves handled the wrong way (ADR 0060).

The mail butler sorts every mail; sometimes it sorts one wrongly, e.g. a payment receipt as
"info" although it is an incoming invoice. Its proposals are then done (category A runs by
rule), so nothing in the inbox is left to reject. Here a person says "falsch eingeordnet,
stattdessen …" on any proposal about a mail:

- **What can be chosen** comes from declarations, never from a model: skills offered for mails
  (``suggest_for: [mail]``) and, for each attachment, the skills offered for uploads
  (``suggest_for: [upload]``). Inputs are built here from the stored mail and attachment.
- **The chosen skill runs with normal approval.** A click starts it; its proposal waits in the
  inbox like any other. An open proposal about the mail is closed with a note; a proposal that
  already ran stays as it is (what ran is not undone).
- **The Outlook label** is corrected by running ``mark-mail`` again (category A, rules apply),
  only if the mail was marked before.
- **Learning**: the person may keep a sentence for the future. It is the person's own text
  (prefilled by code), so it is stored as a confirmed fact (``jeeves.memory.add_fact``) and
  reaches the triage like every confirmed fact. Changes to a repository skill itself still go
  through a pull request and Christian's merge.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction

from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import MailMessage
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN
from jeeves.memory import service as memory
from jeeves.skills.definition import SkillInvalid
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload

from . import noise
from .archive import is_business
from .models import Task
from .service import OfferError, candidates_for, submit, upload_candidates, upload_inputs

MARK_SKILL = "mark-mail"
SUBJECT_IN_FACT = 120
# Stands for the option in the suggested fact until the person clicks one.
CHOICE = "[deine Wahl]"


@dataclass(frozen=True)
class Option:
    """One way to handle the mail instead: a skill, on the mail or on one attachment."""

    key: str
    skill: str
    label: str
    description: str
    inputs: dict
    attachment: str = ""


def mail_candidates() -> list:
    return candidates_for("mail")


def _mail(urn) -> MailMessage | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if (parsed.system, parsed.type) != ("jeeves", "mail") or not parsed.id.isdigit():
        return None
    return MailMessage.objects.select_related("mailbox").filter(pk=int(parsed.id)).first()


def _run_id(proposal: Proposal, prefix: str) -> int | None:
    if not proposal.run_urn.startswith(prefix):
        return None
    value = proposal.run_urn.removeprefix(prefix)
    return int(value) if value.isdigit() else None


def _skill_run(proposal: Proposal) -> SkillRun | None:
    pk = _run_id(proposal, "jeeves:run:")
    return SkillRun.objects.filter(pk=pk).first() if pk is not None else None


def mail_of(proposal: Proposal) -> MailMessage | None:
    """The mail a proposal is about: a skill run's ``mail_urn`` or the mail of the event an
    agent (the mail butler) ran for. ``None`` for anything else."""
    run = _skill_run(proposal)
    if run is not None:
        return _mail((run.inputs or {}).get("mail_urn", ""))
    pk = _run_id(proposal, "jeeves:agentrun:")
    agent_run = AgentRun.objects.filter(pk=pk).first() if pk is not None else None
    if agent_run is None:
        return None
    event = (agent_run.inputs or {}).get("event") or {}
    return _mail(event.get("object_urn", "")) if isinstance(event, dict) else None


def _attachments(mail: MailMessage, user) -> list[Upload]:
    ids = []
    for item in mail.attachments or []:
        try:
            parsed = URN.parse(str(item.get("urn")))
        except (InvalidURN, AttributeError):
            continue
        if parsed.type == "upload" and parsed.id.isdigit():
            ids.append(int(parsed.id))
    found = {u.pk: u for u in Upload.objects.filter(pk__in=ids, uploaded_by=user)}
    return [found[i] for i in ids if i in found]


def options(proposal: Proposal) -> list[Option]:
    """What the person can choose instead, in a fixed order: mail skills, then the upload
    skills per attachment. Empty if the proposal is not about a mail."""
    mail = mail_of(proposal)
    if mail is None:
        return []
    mail_urn = str(mail.urn)
    result = [
        Option(f"mail:{s.name}", s.name, s.label, s.description, {"mail_urn": mail_urn})
        for s in mail_candidates()
        if s.name != proposal.skill
    ]
    # The business archive relabels nothing in Outlook and has no place in a mail's correction.
    skills = [
        s for s in upload_candidates() if s.name != proposal.skill and not is_business(s.name)
    ]
    for upload in _attachments(mail, proposal.on_behalf_of):
        for s in skills:
            result.append(
                Option(
                    f"upload:{upload.pk}:{s.name}",
                    s.name,
                    s.label,
                    s.description,
                    {**upload_inputs(upload), "instruction": s.label},
                    attachment=upload.original_name,
                )
            )
    return result


def _was_marked(mail_urn: str) -> bool:
    return SkillRun.objects.filter(skill=MARK_SKILL, inputs__mail_urn=mail_urn).exists()


def _previous(proposal: Proposal) -> str:
    """How Jeeves handled the mail, in a few words, for the suggested fact."""
    run = _skill_run(proposal)
    if proposal.skill == MARK_SKILL and run is not None:
        kind = str((run.inputs or {}).get("kind") or "")
        if kind:
            return f"„{kind}“"
    try:
        label = load_skill(proposal.skill).label
    except SkillInvalid:
        label = ""
    return f"„{label or proposal.skill}“"


def suggested_fact(proposal: Proposal, option: Option | None = None) -> str:
    """A sentence for the memory, built by code; the person edits it before keeping it.
    Without ``option`` it holds ``CHOICE``, replaced by the label of the option clicked."""
    mail = mail_of(proposal)
    if mail is None:
        return ""
    subject = " ".join((mail.subject or "").split())[:SUBJECT_IN_FACT]
    target = f"„{option.label}“" if option else CHOICE
    return (
        f"Mails von {mail.sender or 'diesem Absender'} wie „{subject}“ sind ein Fall für "
        f"{target}, nicht für {_previous(proposal)}."
    )


@dataclass(frozen=True)
class Outcome:
    task: Task
    option: Option
    marked: Task | None
    fact: object | None


def reclassify(proposal: Proposal, key: str, *, by_user, remember: str = "") -> Outcome:
    """Run the chosen option on the proposal's mail; close the proposal if it is still open,
    correct the Outlook label and keep ``remember`` as a confirmed fact."""
    option = next((o for o in options(proposal) if o.key == key), None)
    mail = mail_of(proposal)
    if option is None or mail is None:
        raise OfferError("Das lässt sich hier nicht wählen.", reason="not_offered")
    mail_urn = str(mail.urn)
    # A person's labels on the mail win (ADR 0099).
    contexts = context.person_contexts(mail_urn)
    if contexts is None:
        contexts = list(proposal.contexts or mail.mailbox.contexts or [])
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.SKILL, name=option.skill, origin_urn=mail_urn, status__in=Task.OPEN
        ).exists():
            raise OfferError("Die Mail ist dort schon in Arbeit.", reason="mail_running")
        note = f"Falsch eingeordnet, stattdessen: {option.label}"
        if proposal.status in Proposal.OPEN:
            approvals.reject(proposal, by_user=by_user, note=note)
        task = submit(
            Task.Kind.SKILL,
            option.skill,
            option.inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=mail_urn,
            contexts=contexts,
            chosen=bool(option.attachment),
        )
        marked = None
        if _was_marked(mail_urn) and option.skill != MARK_SKILL:
            marked = submit(
                Task.Kind.SKILL,
                MARK_SKILL,
                {"mail_urn": mail_urn, "kind": "reclassified", "proposed": True},
                on_behalf_of=by_user,
                origin=Task.Origin.USER,
                origin_urn=mail_urn,
                contexts=contexts,
            )
        # The triage was wrong: a hidden mail comes back into the context (ADR 0072).
        noise.keep(mail_urn, by_user=by_user)
        fact = None
        remember = (remember or "").replace(CHOICE, f"„{option.label}“").strip()
        if remember:
            fact = memory.add_fact(remember, by_user=by_user, contexts=contexts)
        audit.record(
            action="orchestration.proposal_reclassified",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=proposal.urn,
            skill=proposal.skill,
            contexts=contexts,
            details={
                "mail": mail_urn,
                "skill": option.skill,
                "task": str(task.urn),
                "marked": str(marked.urn) if marked else "",
                "fact": str(fact.urn) if fact else "",
            },
        )
    return Outcome(task=task, option=option, marked=marked, fact=fact)


def corrections(proposal: Proposal) -> list[Task]:
    """Tasks a person started for this proposal's mail, newest first (not the relabelling)."""
    mail = mail_of(proposal)
    if mail is None:
        return []
    return list(
        Task.objects.filter(kind=Task.Kind.SKILL, origin=Task.Origin.USER, origin_urn=str(mail.urn))
        .exclude(name=MARK_SKILL)
        .order_by("-created_at")[:5]
    )
