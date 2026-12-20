"""Writing from a matter ("Vorgang"): a mail that is sent after approval, or a letter as Word
(ADR 0108).

Until now a matter could only answer one of its mails, as an Outlook draft. A mail to someone
new, or a letter, needed a detour through a todo and the case worker. Both start on the matter
page now, only by a click, and only through this module:

- **Mail**: the person picks the mailbox (preselected by code from the matter's context labels)
  and the recipient (an address offered by code from the matter's own mails, or one typed), or
  picks a mail of the matter to answer. The skill ``matter-mail`` writes subject and text with
  everything attached to the matter and writes nothing. Code then hands that text to
  ``jeeves.orchestration.outgoing_mail.propose`` (origin ``matter``): one category C proposal,
  fixed, sent once after the person's approval, body editable and files attachable before
  that (ADR 0073, ADR 0098). Mailbox and recipient come from the person's pick only, never from
  the model; a reply goes to the mail's sender from the mailbox it arrived in.
- **Letter**: the person picks the sender label (``privat``, ``perculasoft``, ``gds``,
  preselected from the matter's labels). The skill ``matter-letter`` writes recipient block,
  subject and text and writes nothing; the Word file is rendered by code on each click in the
  sender's brand (``jeeves.orchestration.office.matter_letter_word``, ADR 0090). Nothing is
  stored besides the run's result.

Both runs carry the matter as origin, so their results show in the matter's timeline.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from jeeves.connections.models import Mailbox, MailMessage, SentMail
from jeeves.context.models import Matter
from jeeves.skills.models import SkillRun

from . import matters, outgoing_mail, service
from .models import Task

MAIL_SKILL = "matter-mail"
LETTER_SKILL = "matter-letter"
SKILLS = (MAIL_SKILL, LETTER_SKILL)
SENDERS = {"privat": "Privat", "perculasoft": "Perculasoft e.K.", "gds": "GDS mbH"}
HINT_MAX = 2000
NAME_MAX = 200
ADDRESSEE_MAX = 300
RECIPIENTS_MAX = 8


class WritingError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


# What the form offers -------------------------------------------------------------------


def mailboxes() -> list[Mailbox]:
    """The mailboxes a mail can go out from (the same list as "Neue Mail")."""
    return outgoing_mail.senders()


def suggested_mailbox(matter: Matter) -> Mailbox | None:
    """The mailbox the matter's context labels point to, if exactly one fits; only a
    preselection, the person picks."""
    try:
        return outgoing_mail.resolve_sender(matter=matter).mailbox
    except outgoing_mail.OutgoingError:
        return None


def suggested_sender(matter: Matter) -> str:
    """The first of the matter's labels that is a letter sender, else ""."""
    return next((label for label in matter.contexts or [] if label in SENDERS), "")


def _own_addresses() -> set[str]:
    return {a.lower() for a in Mailbox.objects.values_list("address", flat=True)}


def _mail_of(urn: str) -> MailMessage | None:
    pk = urn.removeprefix("jeeves:mail:")
    return MailMessage.objects.filter(pk=int(pk)).first() if pk.isdigit() else None


def recipient_candidates(matter: Matter) -> list[dict]:
    """Addresses a mail about this matter might go to, found by code, never by a model: the
    senders of the matter's mails and the recipients of mails Christian sent in their threads.
    Own mailboxes are left out. Only an offer: the recipient is what the person picks."""
    own = _own_addresses()
    found: dict[str, dict] = {}
    conversations = set()
    for row in matters.mails(matter):
        mail = _mail_of(row["item"].urn)
        if mail is None:
            continue
        if mail.conversation_id:
            conversations.add(mail.conversation_id)
        key = mail.sender.strip().lower()
        if key and key not in own:
            found.setdefault(key, {"address": key, "name": "", "count": 0})["count"] += 1
    if conversations:
        for address, name in SentMail.objects.filter(conversation_id__in=conversations).values_list(
            "recipient", "recipient_name"
        ):
            key = address.strip().lower()
            if not key or key in own:
                continue
            entry = found.setdefault(key, {"address": key, "name": "", "count": 0})
            entry["count"] += 1
            entry["name"] = entry["name"] or " ".join((name or "").split())[:NAME_MAX]
    ranked = sorted(found.values(), key=lambda e: (-e["count"], e["address"]))
    return [{"address": e["address"], "name": e["name"]} for e in ranked[:RECIPIENTS_MAX]]


# Starting a run -------------------------------------------------------------------------


def _hint(hint: str) -> dict:
    hint = (hint or "").strip()
    return {"hint": hint[:HINT_MAX]} if hint else {}


def _submit(matter: Matter, skill: str, inputs: dict, *, by_user, followup: str = "") -> Task:
    with transaction.atomic():
        if Task.objects.filter(
            kind=Task.Kind.SKILL, name=skill, origin_urn=str(matter.urn), status__in=Task.OPEN
        ).exists():
            raise WritingError("This already runs for the matter.", reason="running")
        task = service.submit(
            Task.Kind.SKILL,
            skill,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(matter.urn),
            contexts=list(matter.contexts or []),
            followup=followup,
        )
        matters._record(
            "matter_writing_requested",
            matter,
            by_user=by_user,
            details={"skill": skill, "task": str(task.urn)},
        )
    return task


def write_mail(
    matter: Matter,
    *,
    by_user,
    mailbox: Mailbox | None = None,
    to: str = "",
    to_name: str = "",
    reply_to: str = "",
    hint: str = "",
) -> Task:
    """Let ``matter-mail`` write a mail about the matter. A reply (``reply_to``, a mail of the
    matter) goes to that mail's sender from the mailbox it arrived in; a new mail goes to ``to``
    from ``mailbox``, both the person's pick."""
    inputs = {"matter_urn": str(matter.urn), "title": matter.title[:300]}
    if reply_to:
        if reply_to not in [r["item"].urn for r in matters.mails(matter)]:
            raise WritingError("The mail is not part of the matter.", reason="mail")
        inputs["mail_urn"] = reply_to
    else:
        if mailbox is None or mailbox not in mailboxes():
            raise WritingError("Pick the mailbox.", reason="mailbox")
        to = (to or "").strip().lower()
        try:
            validate_email(to)
        except ValidationError as exc:
            raise WritingError("Invalid recipient.", reason="recipient") from exc
        inputs.update(mailbox_urn=str(mailbox.urn), to=to)
        name = " ".join((to_name or "").split())[:NAME_MAX]
        if name:
            inputs["to_name"] = name
    inputs.update(_hint(hint))
    return _submit(matter, MAIL_SKILL, inputs, by_user=by_user, followup=Task.Followup.MATTER_MAIL)


def write_letter(matter: Matter, *, by_user, sender: str, addressee: str = "", hint: str = ""):
    """Let ``matter-letter`` write a letter about the matter, from the picked sender label."""
    if sender not in SENDERS:
        raise WritingError("Unknown sender.", reason="sender")
    inputs = {"matter_urn": str(matter.urn), "title": matter.title[:300], "sender": sender}
    addressee = " ".join((addressee or "").split())[:ADDRESSEE_MAX]
    if addressee:
        inputs["addressee"] = addressee
    inputs.update(_hint(hint))
    return _submit(matter, LETTER_SKILL, inputs, by_user=by_user)


# After the run --------------------------------------------------------------------------


def apply_mail(task: Task, run: SkillRun | None) -> str:
    """Code, not the model, turns the written mail into the sending proposal. Targets come only
    from the task's inputs (the person's pick). Returns the proposal's URN, or "" when there is
    none; the reason is kept on the run as ``error_type`` (``mail_<reason>``)."""
    if run is None or run.status != SkillRun.Status.OK or not isinstance(run.result, dict):
        return ""
    inputs = task.inputs or {}
    matter_id = str(inputs.get("matter_urn", "")).removeprefix("jeeves:matter:")
    reply_to = str(inputs.get("mail_urn") or "")
    try:
        proposal = outgoing_mail.propose(
            by_user=task.on_behalf_of,
            kind="reply" if reply_to else "new",
            text=str(run.result.get("text") or ""),
            subject="" if reply_to else str(run.result.get("subject") or ""),
            to="" if reply_to else str(inputs.get("to") or ""),
            sender="" if reply_to else str(inputs.get("mailbox_urn") or ""),
            mail_urn=reply_to,
            matter_id=int(matter_id) if matter_id.isdigit() else None,
            origin="matter",
            run_urn=str(run.urn),
        )
    except outgoing_mail.OutgoingError as exc:
        SkillRun.objects.filter(pk=run.pk).update(error_type=f"mail_{exc.reason}"[:100])
        return ""
    SkillRun.objects.filter(pk=run.pk).update(proposal_urn=str(proposal.urn))
    return str(proposal.urn)


def letter_run(matter: Matter, run_id: int) -> SkillRun:
    """One successful letter of this matter (for its Word file)."""
    task_urns = [
        str(t.urn)
        for t in Task.objects.filter(
            kind=Task.Kind.SKILL, name=LETTER_SKILL, origin_urn=str(matter.urn)
        )
    ]
    run = SkillRun.objects.filter(
        pk=run_id, task_urn__in=task_urns, status=SkillRun.Status.OK
    ).first()
    if run is None or not isinstance(run.result, dict):
        raise WritingError("No such letter for this matter.", reason="run")
    return run
