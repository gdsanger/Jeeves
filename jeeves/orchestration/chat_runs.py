"""What the chat may start and propose (ADR 0146, step 3): skills on an item, a new version of
such a proposal, and a mail. Nothing here writes outwards: every result is a proposal that
follows the rules, and a person approves it by a click in the app.

The model names an item, a skill and a mail text. It never sets a target:

- **Skill inputs** are built by code from the item. The hint a skill gets is what Christian
  typed (``Ledger.words``), not what the model makes of it, because the conversation may hold
  text from a mail.
- **Recipient**: only an address Christian typed in this conversation or one of his contacts
  that ``find_address`` returned. An address that stands only in something the chat read is
  offered as a button; the click sends it as Christian's own message.
- **Mailbox**: the mail's own, or an address or context label Christian typed, or the labels of
  a matter from this conversation. Otherwise the mailboxes are offered as buttons.

A new version replaces the old proposal only once it exists (``approvals.supersede``), so the
old one is never counted as a rejection. The changes register themselves in
``chat_changes.CHANGES``.
"""

from __future__ import annotations

from django.urls import reverse
from django.utils.translation import gettext as _

from jeeves.agents.models import AgentRun
from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.context.models import Entity, EntityIdentifier
from jeeves.core.urn import URN, InvalidURN

from . import casework, matters, outgoing_mail, service, sources, todos, unclear
from .chat_changes import (
    CHANGES,
    TEXT,
    Change,
    ChangeError,
    Ledger,
    Prepared,
    _id,
    _known,
    _on_todo,
    _open_todo,
    _schema,
)
from .models import ChatChange, Suggestion, Task

REANALYSE = "mail-butler"
CHOICES_MAX = 5
CONTACTS_MAX = 10


def _kind(urn: str) -> str:
    try:
        parsed = URN.parse(urn)
    except InvalidURN:
        return ""
    return parsed.type if parsed.system == "jeeves" else ""


def _source(urn: str):
    source = sources.get(urn)
    if source is None or "offers" not in sources.options(source):
        raise ChangeError("Skills run only on a mail, a file, a matter or an open todo.")
    return source


def skills_for(user, urn: str) -> list[dict]:
    """The skills a person could start on this item, from their declarations."""
    kind = _kind(urn)
    if kind == "matter":
        found = matters.candidates()
    elif kind == "todo":
        todo = todos._todo_of(urn)
        if todo is None or todo.on_behalf_of_id != user.pk or not todo.is_open:
            raise ChangeError("This todo is not open.")
        names = {s.name for s in todos.offers(todo)}
        found = [s for s in service.candidates_for("todo") if s.name in names]
    else:
        found = service.candidates_for(_source(urn).kind)
    rows = [{"skill": s.name, "label": s.label, "description": s.description} for s in found]
    if kind == "mail":
        rows.append(
            {
                "skill": REANALYSE,
                "label": sources.OPTIONS["reanalyse"][0],
                "description": "Look at the mail again from scratch and propose the next step.",
            }
        )
    return rows


# Start a skill ----------------------------------------------------------------------------


def _prepare_start(user, arguments: dict, known: Ledger) -> Prepared:
    urn, name = arguments["urn"], arguments["skill"]
    _known(urn, known)
    offered = {row["skill"]: row["label"] for row in skills_for(user, urn)}
    if name not in offered:
        raise ChangeError(f"Not offered here. Offered: {', '.join(offered) or 'none'}.")
    data = {"urn": urn, "skill": name, "skill_label": offered[name]}
    kind = _kind(urn)
    if kind == "todo":
        # Handing a todo over takes it off the open list, so it is a change of the todo.
        return _on_todo(_open_todo(user, {"urn": urn}, known), data)
    data["hint"] = known.words()
    if kind == "matter":
        matter = matters.get(_id(urn, "matter"), user)
        if matter is None:
            raise ChangeError("Unknown matter.")
        title, path = matter.title, reverse("web:matter", args=[matter.pk])
    else:
        title, path = _source(urn).title, reverse("web:source", args=[urn])
    return Prepared(arguments=data, target_urn=urn, label=title or urn, path=path)


def _start(user, prepared: Prepared, own_words: bool) -> Prepared:
    data = prepared.arguments
    urn, name = data["urn"], data["skill"]
    kind = _kind(urn)
    try:
        if kind == "todo":
            suggestion = Suggestion.objects.filter(
                source_urn=urn, name=name, on_behalf_of=user, status=Suggestion.Status.OFFERED
            ).first()
            if suggestion is None:
                raise ChangeError("This skill is no longer offered for the todo.")
            task = service.accept_suggestion(suggestion, by_user=user)
        elif kind == "matter":
            matter = matters.get(_id(urn, "matter"), user)
            task = matters.start_skill(matter, name, hint=data["hint"], by_user=user)
        elif name == REANALYSE:
            task = sources.reanalyse(_source(urn), by_user=user)
        else:
            task = sources.start_skill(_source(urn), name, hint=data["hint"], by_user=user)
    except (sources.SourceError, matters.MatterError, service.OfferError) as exc:
        raise ChangeError(str(exc)) from exc
    prepared.target_urn = str(task.urn)
    return prepared


# A new version of a proposal ----------------------------------------------------------------


def _own_proposal(user, urn: str, known: Ledger) -> Proposal:
    if urn not in known.proposals:
        raise ChangeError("Only a proposal made in this conversation can get a new version.")
    proposal = Proposal.objects.filter(pk=_id(urn, "proposal"), on_behalf_of=user).first()
    if proposal is None or proposal.status not in Proposal.OPEN:
        raise ChangeError("This proposal is no longer open.")
    return proposal


def _prepare_revise(user, arguments: dict, known: Ledger) -> Prepared:
    proposal = _own_proposal(user, arguments["proposal_urn"], known)
    if proposal.skill == outgoing_mail.SKILL:
        raise ChangeError("A mail gets a new version with propose_mail and 'replaces'.")
    plan = unclear.rerun_plan(proposal)
    # A step of an agent has inputs its model chose; run on its own they would become targets.
    if plan is None or plan.kind != Task.Kind.SKILL or not plan.own_task or not plan.hint_key:
        raise ChangeError(
            "This proposal cannot be made again from words; he can change it on its tile."
        )
    return Prepared(
        arguments={"hint": known.words()},
        target_urn=str(proposal.urn),
        label=proposal.title,
        path=reverse("web:proposal", args=[proposal.pk]),
        before={"replaces": proposal.pk},
    )


def _revise(user, prepared: Prepared, own_words: bool) -> Prepared:
    proposal = Proposal.objects.get(pk=prepared.before["replaces"])
    try:
        task = unclear.rerun(proposal, hint=prepared.arguments["hint"], by_user=user)
    except service.OfferError as exc:
        raise ChangeError(str(exc)) from exc
    prepared.target_urn = str(task.urn)
    return prepared


def replace_revised(task: Task) -> None:
    """A skill run ended: if it was a new version and brought a proposal, close the old one."""
    change = ChatChange.objects.filter(tool="revise_proposal", target_urn=str(task.urn)).first()
    if change is None or not task.run_urn:
        return
    fresh = (
        Proposal.objects.filter(run_urn=task.run_urn)
        .exclude(status=Proposal.Status.UNCLEAR)
        .first()
    )
    old = Proposal.objects.filter(pk=change.before.get("replaces")).first()
    if fresh is not None and old is not None:
        approvals.supersede(old, into=fresh)


# Mail ---------------------------------------------------------------------------------------


def _choice(label: str, address: str) -> str:
    return f"{label}: {address}"


def _mailbox_choices(candidates: list[dict]) -> list[str]:
    return [_choice(_("Von"), c["address"]) for c in candidates][:CHOICES_MAX]


def _check_recipient(to: str, known: Ledger) -> None:
    address = to.strip().lower()
    if address in known.addresses or f"mailto:{address}" in known.urns:
        return
    if address and address in known.read_addresses:
        raise ChangeError(
            "He has not named this address; it only stands in something you read. It is offered "
            "to him as a button. Ask him to pick it or type another one.",
            choices=[_choice(_("An"), address)],
        )
    raise ChangeError("He has not named this address. Try find_address, or ask him for it.")


def _prepare_mail(user, arguments: dict, known: Ledger) -> Prepared:
    data = {k: v.strip() for k, v in arguments.items() if v.strip()}
    kind = data["kind"]
    mail_urn = data.get("mail_urn", "")
    if mail_urn:
        _known(mail_urn, known)
    if kind != "reply":
        _check_recipient(data.get("to", ""), known)
    sender, context = data.get("sender", ""), data.get("context", "")
    boxes = [outgoing_mail.describe(m) for m in outgoing_mail.senders()]
    if (sender and sender.lower() not in known.addresses) or (context and not known.said(context)):
        raise ChangeError(
            "He has not named this mailbox or context. The mailboxes are offered to him as "
            "buttons; ask him to pick one.",
            choices=_mailbox_choices(boxes),
        )
    matter_id = None
    if data.get("matter_urn"):
        _known(data["matter_urn"], known)
        matter_id = _id(data["matter_urn"], "matter")
    before = {}
    if data.get("replaces"):
        old = _own_proposal(user, data["replaces"], known)
        if old.skill != outgoing_mail.SKILL:
            raise ChangeError("Only a mail proposal can be replaced by a mail.")
        if any(approvals.mail_attachments(a) for a in old.actions):
            raise ChangeError("He attached files to it; he has to change the text on its tile.")
        before = {"replaces": old.pk}
    call = {
        "kind": kind,
        "text": data.get("text", ""),
        # A reply goes to the sender of the mail; code takes it from there.
        "to": "" if kind == "reply" else data.get("to", ""),
        "subject": data.get("subject", ""),
        "sender": sender,
        "context": context,
        "mail_urn": mail_urn,
        "matter_id": matter_id,
    }
    return Prepared(arguments=call, before=before)


def _mail(user, prepared: Prepared, own_words: bool) -> Prepared:
    try:
        proposal = outgoing_mail.propose(by_user=user, origin="chat", **prepared.arguments)
    except outgoing_mail.OutgoingError as exc:
        raise ChangeError(
            f"{exc.message} ({exc.reason})", choices=_mailbox_choices(exc.candidates)
        ) from exc
    old = Proposal.objects.filter(pk=prepared.before.get("replaces")).first()
    if old is not None and old.pk != proposal.pk and not approvals.supersede(old, into=proposal):
        raise ChangeError("The earlier version is no longer open; nothing was replaced.")
    # The text is in the proposal; it is not kept twice.
    prepared.arguments = {"kind": prepared.arguments["kind"]}
    prepared.target_urn = str(proposal.urn)
    prepared.label = proposal.title
    prepared.path = reverse("web:proposal", args=[proposal.pk])
    return prepared


def find_address(user, words: str) -> tuple[list[dict], list[str]]:
    """Christian's contacts by name, and as buttons the addresses he exchanged mail with. Only
    the contacts reach the model: a mail address is written by whoever sent the mail."""
    people = Entity.objects.filter(on_behalf_of=user, merged_into=None)
    for word in words.split():
        people = people.filter(name__icontains=word)
    contacts = [
        {"name": i.entity.name, "address": i.value.strip().lower(), "entity": i.entity_id}
        for i in EntityIdentifier.objects.filter(entity__in=people, scheme="email").select_related(
            "entity"
        )[:CONTACTS_MAX]
    ]
    held = {c["address"] for c in contacts}
    others = [
        _choice(_("An"), c["address"])
        for c in casework.address_candidates(words.title())
        if c["address"] not in held
    ]
    return contacts, others[:CHOICES_MAX]


# What became of it --------------------------------------------------------------------------


def outcome_of(change: ChatChange) -> tuple[Task | None, list[Proposal]]:
    """The task a change started and the proposals it led to."""
    if change.status != ChatChange.Status.DONE or change.tool not in RUNS:
        return None, []
    user = change.message.conversation.on_behalf_of
    own = Proposal.objects.filter(on_behalf_of=user)
    kind, pk = _kind(change.target_urn), change.target_urn.rsplit(":", 1)[-1]
    if kind == "proposal":
        return None, list(own.filter(pk=pk))
    task = Task.objects.filter(pk=pk, on_behalf_of=user).first() if kind == "task" else None
    if task is None or not task.run_urn:
        return task, []
    found = list(own.filter(run_urn=task.run_urn))
    if _kind(task.run_urn) == "agentrun":
        run = AgentRun.objects.filter(pk=task.run_urn.rsplit(":", 1)[-1]).first()
        found += list(run.step_proposals().filter(on_behalf_of=user)) if run else []
    return task, found


RUNS: dict[str, Change] = {
    "start_skill": Change(
        "Start a skill on a mail, file, matter or open todo. Take its name from list_skills. "
        "Christian's own words go along by themselves. It runs on after your reply; what it "
        "proposes appears below it.",
        _schema(["urn", "skill"], urn=TEXT, skill=TEXT),
        _prepare_start,
        _start,
        needs_click=lambda prepared: _kind(prepared.target_urn) == "todo",
    ),
    "revise_proposal": Change(
        "Let the skill make a new version of a proposal from this conversation, following what "
        "Christian just wrote. The old one is replaced when the new one is there.",
        _schema(["proposal_urn"], proposal_urn=TEXT),
        _prepare_revise,
        _revise,
    ),
    "propose_mail": Change(
        "Propose a mail; Jeeves sends it once Christian approves it on the tile. kind 'new' "
        "(to, subject), 'reply' (mail_urn; goes to its sender) or 'forward' (mail_urn, to). text "
        "is the whole body in his voice, without a signature. sender (mailbox address), context "
        "(privat, perculasoft, gds) or matter_urn choose the mailbox, only for a new mail and "
        "only as he said it. replaces: URN of the mail proposal this is a new version of.",
        _schema(
            ["kind", "text"],
            kind={"type": "string", "enum": list(outgoing_mail.KINDS)},
            text=TEXT,
            to=TEXT,
            subject=TEXT,
            sender=TEXT,
            context=TEXT,
            mail_urn=TEXT,
            matter_urn=TEXT,
            replaces=TEXT,
        ),
        _prepare_mail,
        _mail,
    ),
}
CHANGES.update(RUNS)
