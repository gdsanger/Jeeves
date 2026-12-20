"""Mails Christian asks for in a chat, or writes in the app, sent through Jeeves from the right
mailbox (ADR 0074, ADR 0077).

Claude (chat) can connect to only one Microsoft 365 app registration, but Christian writes from
several mailboxes in several tenants (private, Perculasoft, GDS). The Jeeves MCP server
therefore offers ``propose_mail``: Claude hands over the text it wrote with Christian, Jeeves
picks the mailbox by code and creates one proposal. Nothing leaves Jeeves before Christian
approves that proposal in the app; then Jeeves sends it, once.

- **Kinds**: a new mail to one recipient (``send_mail``), a reply to the sender of a mail Jeeves
  received (``reply_to_mail``, in the mail's thread) and a forward of such a mail to one
  recipient (``send_forward``).
- **Mailbox** (``resolve_sender``), decided by code, never guessed: a reply or forward goes out
  from the mailbox the mail arrived in; otherwise a named sender (mailbox address or URN), else
  the context label (``privat``, ``perculasoft``, ``gds`` …) or the labels of a matter, matched
  against each mailbox's default contexts. No match, or more than one, is an error that lists
  the candidates so that Claude asks Christian instead of choosing.
- **Recipient**: from the mail for a reply; for a new mail or a forward the one address Christian
  gave in the chat, passed by the MCP call made on his behalf. Jeeves' own models never set it.
  The proposal page shows sender, recipient and subject before anything else.
- **Category C, fixed**: no rule lowers it, sending cannot be undone. The body can be edited as
  HTML before approval (ADR 0073); the mailbox's signature is appended by code. The tool gate
  applies as for every write: classified tools only, the connection's daily write limit, never
  retried.
- The same open proposal is not created twice: a second identical call returns the first one.
- **From the app** (``origin="app"``, "Neue Mail" on the dashboard): the same proposal, the
  mailbox picked by the person from ``senders()`` and passed as a named sender, the recipient
  typed by the person (ADR 0077).
- **From a matter** (``origin="matter"``, ADR 0108): the text the skill ``matter-mail`` wrote,
  handed over by code (``jeeves.orchestration.matter_writing``); mailbox and recipient are the
  person's pick on the matter page, the proposal points to the skill run (``run_urn``).
- **After a meeting** (``origin="meeting"``, ADR 0123): text built by code from the points the
  person took and edited by them, to a contact address of the meeting they picked.
- **Files** (``attach_uploaded``, ADR 0098): a person uploads files on the proposal page (or
  with "Neue Mail") before approving. They are stored like every upload and go into the action
  as markers in the target argument ``attachments``; nothing is indexed or offered for them,
  and the chat never names a file.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal, fingerprint
from jeeves.audit import service as audit
from jeeves.connections.m365_tools import SUBJECT_MAX, TARGET_ARGS
from jeeves.connections.models import Connection, Mailbox, MailMessage, Tool
from jeeves.core.urn import URN, InvalidURN
from jeeves.storage import service as storage

from . import matters, todos

SKILL = "chat-mail"
CATEGORY = "C"
KINDS = ("new", "reply", "forward")
TOOLS = {"new": "send_mail", "reply": "reply_to_mail", "forward": "send_forward"}
BODY_ARG = {"new": "text", "reply": "text", "forward": "comment"}
TEXT_MAX = 20_000
LABEL_MAX = 50
ORIGINS = {
    "chat": "Aus dem Chat",
    "app": "In der App geschrieben",
    "matter": "Am Vorgang geschrieben",
    "meeting": "Nach einer Besprechung",
}


class OutgoingError(Exception):
    """Why no proposal was made. ``candidates`` lists the mailboxes to choose from, where the
    mailbox was the problem."""

    def __init__(self, message: str, *, reason: str, candidates: list[dict] | None = None):
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.candidates = candidates or []


@dataclass(frozen=True)
class Resolved:
    mailbox: Mailbox
    why: str
    mail: MailMessage | None = None
    labels: list[str] = field(default_factory=list)


def senders() -> list[Mailbox]:
    """The mailboxes a mail can go out from: one per address of an active Microsoft 365
    connection (the same list reminders are drafted in)."""
    return todos.reminder_mailboxes()


def describe(mailbox: Mailbox) -> dict:
    return {
        "mailbox_urn": str(mailbox.urn),
        "address": mailbox.address,
        "contexts": _labels(mailbox.contexts),
        "connection": mailbox.connection.slug,
        "signature": bool(mailbox.signature.strip()),
    }


def _labels(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list | tuple):
        return []
    return [str(v).strip().lower()[:LABEL_MAX] for v in values if str(v).strip()]


def _same(a: Mailbox, b: Mailbox) -> bool:
    return a.connection_id == b.connection_id and a.address.lower() == b.address.lower()


def _mail(urn: str) -> MailMessage | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if (parsed.system, parsed.type) != ("jeeves", "mail") or not parsed.id.isdigit():
        return None
    return (
        MailMessage.objects.select_related("mailbox__connection").filter(pk=int(parsed.id)).first()
    )


def _named(sender: str, candidates: list[Mailbox]) -> Mailbox | None:
    sender = sender.strip().lower()
    for mailbox in candidates:
        if sender in (str(mailbox.urn), mailbox.address.lower()):
            return mailbox
    return None


def resolve_sender(
    *, sender: str = "", context: str = "", mail: MailMessage | None = None, matter=None
) -> Resolved:
    """The mailbox to send from, or ``OutgoingError`` when it is not unambiguous."""
    candidates = senders()
    listed = [describe(m) for m in candidates]
    named = _named(sender, candidates) if sender.strip() else None
    if sender.strip() and named is None:
        raise OutgoingError("Unknown sender mailbox.", reason="unknown_sender", candidates=listed)
    labels = _labels([context]) if context.strip() else []
    if mail is not None:
        mailbox = next((m for m in candidates if _same(m, mail.mailbox)), None)
        if mailbox is None:
            raise OutgoingError("The mail's mailbox is not active.", reason="mailbox_inactive")
        if named is not None and not _same(named, mailbox):
            raise OutgoingError(
                "A reply or forward goes out from the mailbox the mail arrived in.",
                reason="conflict",
                candidates=[describe(mailbox)],
            )
        own = _labels(mailbox.contexts)
        if labels and own and not set(labels) & set(own):
            raise OutgoingError(
                "The context does not match the mailbox the mail arrived in.",
                reason="conflict",
                candidates=[describe(mailbox)],
            )
        return Resolved(mailbox, "mail", mail=mail, labels=own)
    if named is not None:
        own = _labels(named.contexts)
        if labels and own and not set(labels) & set(own):
            raise OutgoingError(
                "The context does not match the named mailbox.",
                reason="conflict",
                candidates=[describe(named)],
            )
        return Resolved(named, "sender", labels=own)
    why = "context"
    if not labels and matter is not None:
        labels, why = _labels(matter.contexts), "matter"
    if not labels:
        raise OutgoingError("No sender mailbox given.", reason="no_sender", candidates=listed)
    matches = [m for m in candidates if set(labels) & set(_labels(m.contexts))]
    if len(matches) != 1:
        raise OutgoingError(
            "No mailbox fits the context." if not matches else "Several mailboxes fit.",
            reason="no_match" if not matches else "ambiguous",
            candidates=[describe(m) for m in matches] or listed,
        )
    return Resolved(matches[0], why, labels=_labels(matches[0].contexts))


def _recipient(to: str) -> str:
    to = (to or "").strip()
    try:
        validate_email(to)
    except ValidationError as exc:
        raise OutgoingError("Invalid recipient.", reason="recipient") from exc
    return to


def _subject(subject: str, *, reply_to: str = "", prefix: str = "") -> str:
    subject = " ".join((subject or "").split())
    if not subject and reply_to:
        original = " ".join(reply_to.split())
        subject = original if original.lower().startswith(prefix.lower()) else prefix + original
    return subject[:SUBJECT_MAX]


def propose(
    *,
    by_user,
    kind: str,
    text: str,
    to: str = "",
    subject: str = "",
    sender: str = "",
    context: str = "",
    mail_urn: str = "",
    matter_id: int | None = None,
    origin: str = "chat",
    run_urn: str = "",
) -> Proposal:
    """One category C proposal that sends the mail once Christian approves it in the app."""
    if kind not in KINDS:
        raise OutgoingError("Unknown kind.", reason="kind")
    if origin not in ORIGINS:
        raise OutgoingError("Unknown origin.", reason="origin")
    text = (text or "").strip()
    if not text:
        raise OutgoingError("Empty text.", reason="empty")
    if len(text) > TEXT_MAX:
        raise OutgoingError("Text too long.", reason="too_long")
    mail = None
    if mail_urn:
        mail = _mail(mail_urn)
        if mail is None:
            raise OutgoingError("Unknown mail.", reason="unknown_mail")
    elif kind != "new":
        raise OutgoingError("A reply or forward needs the mail.", reason="unknown_mail")
    matter = None
    if matter_id is not None:
        matter = matters.get(int(matter_id), by_user) if str(matter_id).isdigit() else None
        if matter is None:
            raise OutgoingError("Unknown matter.", reason="unknown_matter")
    resolved = resolve_sender(sender=sender, context=context, mail=mail, matter=matter)
    mailbox = resolved.mailbox

    if kind == "reply":
        try:
            recipient = _recipient(mail.sender)
        except OutgoingError as exc:
            raise OutgoingError("The mail has no readable sender.", reason="no_sender") from exc
        if to.strip() and to.strip().lower() != recipient.lower():
            raise OutgoingError(
                "A reply goes to the sender of the mail only.", reason="reply_recipient"
            )
        arguments = {"mail_urn": str(mail.urn), "text": text}
        shown_subject = _subject("", reply_to=mail.subject, prefix="Re: ")
    elif kind == "forward":
        recipient = _recipient(to)
        arguments = {"mail_urn": str(mail.urn), "to": recipient, "comment": text}
        shown_subject = _subject("", reply_to=mail.subject, prefix="WG: ")
    else:
        recipient = _recipient(to)
        shown_subject = _subject(subject)
        if not shown_subject:
            raise OutgoingError("A new mail needs a subject.", reason="subject")
        arguments = {
            "mailbox_urn": str(mailbox.urn),
            "to": recipient,
            "subject": shown_subject,
            "text": text,
        }

    tool = TOOLS[kind]
    connection = mailbox.connection
    if (
        connection.kind != Connection.Kind.M365
        or not Tool.objects.filter(connection=connection, name=tool).exists()
    ):
        raise OutgoingError("The tool is not set up for this mailbox.", reason="unknown_tool")
    action = {
        "name": "send",
        "connection": connection.slug,
        "tool": tool,
        "arguments": arguments,
        "target_args": [arg for arg in TARGET_ARGS[tool] if arg in arguments],
        # What the proposal page shows first; Graph takes the reply's recipient from the mail.
        "shown": {"from": mailbox.address, "to": recipient, "subject": shown_subject},
    }
    title = {
        "new": f"Mail an {recipient} senden",
        "reply": f"Antwort an {recipient} senden",
        "forward": f"Weiterleitung an {recipient} senden",
    }[kind]
    with transaction.atomic():
        existing = Proposal.objects.filter(
            skill=SKILL,
            on_behalf_of=by_user,
            status=Proposal.Status.PENDING,
            fingerprint=fingerprint(CATEGORY, [action]),
        ).first()
        if existing is not None:
            return existing
        proposal = approvals.create(
            skill=SKILL,
            run_urn=run_urn or (str(mail.urn) if mail else str(mailbox.urn)),
            category=CATEGORY,  # never lowered by a rule: sending cannot be undone
            title=title,
            actions=[action],
            on_behalf_of=by_user,
            summary=f"{ORIGINS[origin]}, von {mailbox.address}: „{shown_subject}“.",
            contexts=resolved.labels,
        )
        audit.record(
            action="orchestration.chat_mail_proposed",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=proposal.urn,
            skill=SKILL,
            contexts=resolved.labels,
            details={
                "kind": kind,
                "mailbox": str(mailbox.urn),
                "chosen_by": resolved.why,
                "origin": origin,
            },
        )
    return proposal


def send_view(proposal: Proposal) -> dict | None:
    """What the proposal page shows first for a chat mail: from, to, subject."""
    if proposal.skill != SKILL or not proposal.actions:
        return None
    action = proposal.actions[0]
    shown = action.get("shown") or {}
    arguments = action.get("arguments") or {}
    sender = shown.get("from", "")
    mailbox_urn = str(arguments.get("mailbox_urn") or "")
    if mailbox_urn.startswith("jeeves:mailbox:") and mailbox_urn.rsplit(":", 1)[-1].isdigit():
        mailbox = Mailbox.objects.filter(pk=int(mailbox_urn.rsplit(":", 1)[-1])).first()
        sender = mailbox.address if mailbox else sender
    return {
        "from": sender,
        # The arguments win: they are what is sent.
        "to": arguments.get("to") or shown.get("to", ""),
        "subject": arguments.get("subject") or shown.get("subject", ""),
        "tool": action.get("tool", ""),
    }


def attach_uploaded(
    proposal: Proposal, files, *, by_user, action_index: int, expected_fingerprint: str
) -> Proposal:
    """Store the files a person uploaded for a pending mail and attach them to its action
    (ADR 0098). Every file is stored first; a refused one stops before anything is attached.
    Stored files are not indexed: they are only what goes along with this mail."""
    action = proposal.actions[action_index] if 0 <= action_index < len(proposal.actions) else {}
    if proposal.status != Proposal.Status.PENDING or not approvals.can_attach(action):
        raise approvals.ProposalError("Files cannot be attached here.", reason="not_attachable")
    uploads = []
    for uploaded in files:
        try:
            upload, _created = storage.store(uploaded, uploaded_by=by_user)
        except storage.UploadRejected as exc:
            raise approvals.ProposalError(str(exc), reason=f"file_{exc.reason}") from exc
        uploads.append(upload)
    if not uploads:
        raise approvals.ProposalError("No file.", reason="no_file")
    return approvals.attach_files(
        proposal,
        by_user=by_user,
        action_index=action_index,
        uploads=uploads,
        expected_fingerprint=expected_fingerprint,
    )
