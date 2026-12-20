"""Microsoft 365 as built-in tools behind the tool gate (ADR 0035, ADR 0043, ADR 0049, ADR 0055).

Jeeves' own writes to Microsoft 365 are offered like MCP tools, so they pass the same gate as
any other write (ADR 0018): they are in the catalogue, blocked until a person classifies them,
count against the connection's daily write limit and are never retried. The target of every
tool is the mail (``mail_urn``); it is preset as target argument, so it can only come from a
task's own inputs, a rule or a fixed value, never from model output.

``draft_mail`` (ADR 0055) has no mail to answer: it saves a new mail as a draft in one of the
connection's mailboxes. Its targets are the mailbox (``mailbox_urn``) and the one recipient
(``to``), both preset as target arguments, so they come from the task's own inputs (what the
person typed), never from a model. It never sends; the draft waits in Outlook.

``draft_mail_with_file`` and ``forward_mail`` (ADR 0056) work the same way: a draft with one
stored file attached (the file argument is resolved to its bytes only when the action runs),
a forward of a received mail with its attachments to one recipient, and a reply to its
sender in the mail's thread, each saved in Drafts.

``send_mail`` and ``send_forward`` (ADR 0074) send at once what ``draft_mail`` and
``forward_mail`` would save as drafts: a new mail to one recipient, a forward to one recipient.
They exist for mails Christian asks for in a chat (``jeeves.orchestration.outgoing_mail``) and
run only as an action of a category C proposal a person approved in the app.

``send_mail``, ``send_forward`` and ``reply_to_mail`` take ``attachments`` (ADR 0098): files a
person attached on the proposal page before approving. It is a target argument, so a skill's
model can never fill it; in the proposal each file is an upload marker, read only when the
action runs. All files of one mail together stay below ``JEEVES_MAIL_ATTACHMENT_MAX_BYTES``.

``send_follow_up`` (ADR 0079) sends a reminder in the thread of a mail Christian sent
(``jeeves.orchestration.follow_ups``), to that mail's one recipient. Recipient and mail are
target arguments; the tool checks the recipient against the stored sent mail and refuses once
an answer has arrived, so an approval that comes too late sends nothing.

``list_calendar_events`` is the one reading tool (ADR 0049): the occurrences of a few days in
one calendar of the tenant. It is meant to be classified as *read*; the calendars it may read
are fixed by the connection (``calendar_addresses``), not by the caller.
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
from datetime import date, datetime, time, timedelta

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from jeeves.core.urn import URN, InvalidURN

from . import m365, mail_html
from .catalogue import ToolSpec
from .mcp_client import ToolResult
from .models import Connection, Mailbox, MailMessage, SentMail

TARGET_ARGS = {
    "mark_mail": ["mail_urn"],
    "reply_to_mail": ["mail_urn", "attachments"],
    "trash_mail": ["mail_urn"],
    "draft_mail": ["mailbox_urn", "to"],
    "draft_mail_with_file": ["mailbox_urn", "to"],
    "forward_mail": ["mail_urn", "to"],
    "draft_reply": ["mail_urn"],
    "send_mail": ["mailbox_urn", "to", "attachments"],
    "send_forward": ["mail_urn", "to", "attachments"],
    "send_follow_up": ["sent_mail_urn", "to"],
    "list_calendar_events": [],
}
CALENDAR_DAYS_MAX = 14

LABELS = {
    "proposal": "Vorschlag offen",
    "info": "Info",
    "newsletter": "Werbung",
    "spam": "Spam",
    "personal": "Privat",
    "unclear": "Unklar",
}

MAIL_URN = {"type": "string", "pattern": "^jeeves:mail:[0-9]+$"}
SENT_MAIL_URN = {"type": "string", "pattern": "^jeeves:sent_mail:[0-9]+$"}
# The body as a person edited it in the app's HTML editor (ADR 0073). Sanitized by code before
# it is sent; never written by a model.
HTML_BODY = {
    "type": "string",
    "maxLength": mail_html.HTML_MAX_CHARS,
    "description": "Optional. The body as HTML, edited by a person; replaces the plain text.",
}
# Tool -> the argument that holds the plain body; these tools also take ``html``.
MAIL_BODY_ARGS = {
    "reply_to_mail": "text",
    "draft_reply": "text",
    "forward_mail": "comment",
    "draft_mail": "text",
    "draft_mail_with_file": "text",
    "send_mail": "text",
    "send_forward": "comment",
    "send_follow_up": "text",
}
MAILBOX_URN = {"type": "string", "pattern": "^jeeves:mailbox:[0-9]+$"}
# Files a person attached on the proposal page before approving (ADR 0098). A target argument:
# set by the person (or code acting on the person's request), never by a model. In the proposal
# each file is an upload marker; its bytes are read only when the action runs.
ATTACHMENTS = {
    "type": "array",
    "maxItems": m365.MAIL_ATTACHMENTS_MAX,
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "file": {"type": "string", "description": "The file's bytes, base64."},
        },
        "required": ["name", "file"],
        "additionalProperties": False,
    },
    "description": "Optional. Files a person attached in the app before approving.",
}
# The tools that send at once and take ``attachments``.
ATTACHMENT_TOOLS = ("send_mail", "reply_to_mail", "send_forward")
SUBJECT_MAX = 255
TOOLS = [
    ToolSpec(
        name="mark_mail",
        description=(
            "Set the Outlook categories 'Jeeves' and 'Jeeves: <label>' on a mail Jeeves has "
            "processed. Christian's own categories stay."
        ),
        input_schema={
            "type": "object",
            "properties": {"mail_urn": MAIL_URN, "label": {"type": "string", "enum": list(LABELS)}},
            "required": ["mail_urn", "label"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="reply_to_mail",
        description=(
            "Send a reply to the sender of a mail, from the mailbox it arrived in, with the "
            "mailbox's signature and any files a person attached. The recipient is taken from "
            "the mail."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mail_urn": MAIL_URN,
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
                "attachments": ATTACHMENTS,
            },
            "required": ["mail_urn", "text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="trash_mail",
        description=(
            "Move a mail Jeeves has processed to the mailbox's Deleted Items folder. Recoverable "
            "there; never a permanent delete."
        ),
        input_schema={
            "type": "object",
            "properties": {"mail_urn": MAIL_URN},
            "required": ["mail_urn"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": True},
    ),
    ToolSpec(
        name="draft_mail",
        description=(
            "Save a new mail to one recipient as a draft in one of this tenant's mailboxes, "
            "with the mailbox's signature. Never sends: the draft waits in Outlook's Drafts "
            "folder until Christian sends it himself."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mailbox_urn": MAILBOX_URN,
                "to": {"type": "string", "format": "email"},
                "subject": {"type": "string", "minLength": 1, "maxLength": SUBJECT_MAX},
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
            },
            "required": ["mailbox_urn", "to", "subject", "text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="draft_mail_with_file",
        description=(
            "Save a new mail to one recipient with one stored file attached as a draft in one "
            "of this tenant's mailboxes, with the mailbox's signature. Never sends: the draft "
            "waits in Outlook's Drafts folder until Christian sends it himself."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mailbox_urn": MAILBOX_URN,
                "to": {"type": "string", "format": "email"},
                "subject": {"type": "string", "minLength": 1, "maxLength": SUBJECT_MAX},
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
                "filename": {"type": "string", "minLength": 1, "maxLength": 255},
                "file": {"type": "string", "description": "The file's bytes, base64."},
            },
            "required": ["mailbox_urn", "to", "subject", "text", "filename", "file"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="forward_mail",
        description=(
            "Save a forward of a mail Jeeves received (with its attachments) to one recipient "
            "as a draft in the mailbox it arrived in, with a short comment and the mailbox's "
            "signature. Never sends: the draft waits in Outlook's Drafts folder."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mail_urn": MAIL_URN,
                "to": {"type": "string", "format": "email"},
                "comment": {"type": "string"},
                "html": HTML_BODY,
            },
            "required": ["mail_urn", "to", "comment"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="draft_reply",
        description=(
            "Save a reply to the sender of a mail Jeeves received as a draft in its thread, in "
            "the mailbox it arrived in, with the mailbox's signature. The recipient is taken "
            "from the mail. Never sends: the draft waits in Outlook's Drafts folder."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mail_urn": MAIL_URN,
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
            },
            "required": ["mail_urn", "text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="send_mail",
        description=(
            "Send a new mail to one recipient from one of this tenant's mailboxes, with the "
            "mailbox's signature and any files a person attached; a copy stays in Sent Items. "
            "Sending cannot be undone: only for a proposal Christian approved in the app."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mailbox_urn": MAILBOX_URN,
                "to": {"type": "string", "format": "email"},
                "subject": {"type": "string", "minLength": 1, "maxLength": SUBJECT_MAX},
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
                "attachments": ATTACHMENTS,
            },
            "required": ["mailbox_urn", "to", "subject", "text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="send_forward",
        description=(
            "Forward a mail Jeeves received (with its attachments) to one recipient from the "
            "mailbox it arrived in, with a comment, the mailbox's signature and any files a "
            "person attached. Sending cannot "
            "be undone: only for a proposal Christian approved in the app."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "mail_urn": MAIL_URN,
                "to": {"type": "string", "format": "email"},
                "comment": {"type": "string"},
                "html": HTML_BODY,
                "attachments": ATTACHMENTS,
            },
            "required": ["mail_urn", "to", "comment"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="send_follow_up",
        description=(
            "Send a short reminder in the thread of a mail Christian sent and got no answer to, "
            "to that mail's one recipient, from the mailbox it was sent from, with the "
            "mailbox's signature. Refused once an answer has arrived. Sending cannot be undone: "
            "only for a proposal Christian approved in the app."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sent_mail_urn": SENT_MAIL_URN,
                "to": {"type": "string", "format": "email"},
                "text": {"type": "string", "minLength": 1},
                "html": HTML_BODY,
            },
            "required": ["sent_mail_urn", "to", "text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False},
    ),
    ToolSpec(
        name="list_calendar_events",
        description=(
            "List the appointments in one calendar of this tenant for a few days: subject, "
            "start, end, all-day, location, free/busy, private flag and links. Read only; "
            "bodies and attendees are not read. Only the connection's own calendars."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "calendar": {"type": "string", "format": "email"},
                "start": {"type": "string", "format": "date"},
                "days": {"type": "integer", "minimum": 1, "maximum": CALENDAR_DAYS_MAX},
            },
            "required": ["calendar", "start", "days"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "destructiveHint": False},
    ),
]


def calendar_addresses(connection: Connection) -> list[str]:
    """The calendars Jeeves may read in this tenant: ``config.calendars`` if set (a list of
    addresses, an empty list switches calendars off), else the active mailboxes'."""
    configured = (connection.config or {}).get("calendars")
    if isinstance(configured, list):
        return [a.strip().lower() for a in configured if isinstance(a, str) and "@" in a]
    addresses = Mailbox.objects.filter(connection=connection, enabled=True).values_list(
        "address", flat=True
    )
    return sorted({a.lower() for a in addresses})


class M365Tools:
    """Same interface as ``McpClient`` (``list_tools``, ``call_tool``) for a M365 connection."""

    def __init__(self, connection: Connection, graph: m365.GraphClient | None = None):
        self.connection = connection
        self.graph = graph

    def list_tools(self) -> list[ToolSpec]:
        return list(TOOLS)

    def _mail(self, urn) -> MailMessage | None:
        try:
            parsed = URN.parse(str(urn))
        except InvalidURN:
            return None
        if (parsed.system, parsed.type) != ("jeeves", "mail") or not parsed.id.isdigit():
            return None
        return (
            MailMessage.objects.select_related("mailbox__connection")
            .filter(pk=int(parsed.id), mailbox__connection=self.connection)
            .first()
        )

    def _mailbox(self, urn) -> Mailbox | None:
        try:
            parsed = URN.parse(str(urn))
        except InvalidURN:
            return None
        if (parsed.system, parsed.type) != ("jeeves", "mailbox") or not parsed.id.isdigit():
            return None
        return Mailbox.objects.filter(
            pk=int(parsed.id), connection=self.connection, enabled=True
        ).first()

    def _draft(self, arguments: dict, *, with_file: bool = False, send: bool = False) -> ToolResult:
        mailbox = self._mailbox(arguments.get("mailbox_urn"))
        if mailbox is None:
            return _error("Mailbox not found in this connection.")
        to = arguments.get("to")
        try:
            validate_email(to)
        except ValidationError:
            return _error("Invalid recipient.")
        subject, text = arguments.get("subject"), arguments.get("text")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > SUBJECT_MAX:
            return _error("Invalid subject.")
        if not isinstance(text, str) or not text.strip():
            return _error("Empty text.")
        files = _files(arguments) if send else []
        if isinstance(files, ToolResult):
            return files
        attachment = None
        if with_file:
            attachment = _attachment(arguments)
            if isinstance(attachment, ToolResult):
                return attachment
        graph = self.graph or m365.GraphClient(self.connection)
        if send:
            try:
                m365.send_mail(
                    mailbox,
                    to,
                    subject,
                    text,
                    html=_edited_html(arguments),
                    attachments=files,
                    client=graph,
                )
            except m365.GraphError as exc:
                return _error(f"Graph error {exc.status or exc.code}.")
            return _ok({"mailbox": mailbox.address, "to": to, "sent": True, **_names(files)})
        try:
            draft = m365.create_draft(
                mailbox,
                to,
                subject,
                text,
                html=_edited_html(arguments),
                attachment=attachment,
                client=graph,
            )
        except m365.GraphError as exc:
            return _error(f"Graph error {exc.status or exc.code}.")
        result = {"mailbox": mailbox.address, "to": to, "draft": True, **draft}
        if attachment is not None:
            result["filename"] = attachment.name
        return _ok(result)

    def _follow_up(self, arguments: dict) -> ToolResult:
        try:
            parsed = URN.parse(str(arguments.get("sent_mail_urn")))
        except InvalidURN:
            parsed = None
        if parsed is None or (parsed.system, parsed.type) != ("jeeves", "sent_mail"):
            return _error("Not a sent mail URN.")
        sent = (
            SentMail.objects.select_related("mailbox__connection")
            .filter(pk=int(parsed.id) if parsed.id.isdigit() else 0)
            .filter(mailbox__connection=self.connection)
            .first()
        )
        if sent is None:
            return _error("Sent mail not found in this connection.")
        to = arguments.get("to")
        if not isinstance(to, str) or not sent.recipient or to.lower() != sent.recipient.lower():
            return _error("A follow-up goes to the recipient of the sent mail only.")
        if sent.status != SentMail.Status.WATCHING:
            # Answered, written again or closed after the proposal was made: send nothing.
            return _error("The mail is no longer waiting for an answer.")
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            return _error("Empty text.")
        graph = self.graph or m365.GraphClient(self.connection)
        try:
            m365.reply_to_one(
                sent.mailbox,
                sent.graph_id,
                sent.recipient,
                mail_html.body(arguments, "text"),
                client=graph,
            )
        except m365.GraphError as exc:
            return _error(f"Graph error {exc.status or exc.code}.")
        SentMail.objects.filter(pk=sent.pk).update(reminders=sent.reminders + 1)
        return _ok({"sent_mail_urn": str(sent.urn), "to": sent.recipient, "sent": True})

    def _calendar(self, arguments: dict) -> ToolResult:
        calendar = arguments.get("calendar")
        if not isinstance(calendar, str) or calendar.lower() not in calendar_addresses(
            self.connection
        ):
            return _error("Calendar not readable through this connection.")
        try:
            first = date.fromisoformat(str(arguments.get("start")))
        except ValueError:
            return _error("Invalid start date.")
        days = arguments.get("days")
        if (
            isinstance(days, bool)
            or not isinstance(days, int)
            or not 1 <= days <= CALENDAR_DAYS_MAX
        ):
            return _error("Invalid number of days.")
        zone = timezone.get_current_timezone()
        start = timezone.make_aware(datetime.combine(first, time.min), zone)
        end = timezone.make_aware(datetime.combine(first + timedelta(days=days), time.min), zone)
        # A short HTTP timeout: the calendar sync calls this from a scheduled job (ADR 0049).
        graph = self.graph or m365.GraphClient(
            self.connection, http=httpx.Client(timeout=settings.JEEVES_CALENDAR_HTTP_TIMEOUT)
        )
        try:
            events = m365.list_events(self.connection, calendar.lower(), start, end, client=graph)
        except m365.GraphError as exc:
            return _error(f"Graph error {exc.status or exc.code}.")
        extra = {"truncated": True} if getattr(events, "truncated", False) else {}
        return _ok(
            {
                "calendar": calendar.lower(),
                **extra,
                "events": [
                    {
                        "id": e.graph_id,
                        "subject": e.subject,
                        "start": e.start.isoformat(),
                        "end": e.end.isoformat(),
                        "all_day": e.all_day,
                        "location": e.location,
                        "show_as": e.show_as,
                        "private": e.private,
                        "web_link": e.web_link,
                        "join_url": e.join_url,
                    }
                    for e in events
                ],
            }
        )

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        if name == "list_calendar_events":
            return self._calendar(arguments)
        if name == "draft_mail":
            return self._draft(arguments)
        if name == "draft_mail_with_file":
            return self._draft(arguments, with_file=True)
        if name == "send_mail":
            return self._draft(arguments, send=True)
        if name == "send_follow_up":
            return self._follow_up(arguments)
        mail = self._mail(arguments.get("mail_urn"))
        if mail is None:
            return _error("Mail not found in this connection.")
        files = _files(arguments) if name in ATTACHMENT_TOOLS else []
        if isinstance(files, ToolResult):
            return files
        graph = self.graph or m365.GraphClient(self.connection)
        try:
            if name == "mark_mail":
                label = LABELS.get(arguments.get("label"))
                if label is None:
                    return _error("Unknown label.")
                categories = m365.set_category(mail.mailbox, mail.graph_id, label, client=graph)
                return _ok({"mail_urn": str(mail.urn), "categories": categories})
            if name == "reply_to_mail":
                text = arguments.get("text")
                if not isinstance(text, str) or not text.strip():
                    return _error("Empty reply.")
                body = mail_html.body(arguments, "text")
                m365.reply(mail.mailbox, mail.graph_id, body, attachments=files, client=graph)
                return _ok({"mail_urn": str(mail.urn), "replied": True, **_names(files)})
            if name == "draft_reply":
                text = arguments.get("text")
                if not isinstance(text, str) or not text.strip():
                    return _error("Empty reply.")
                body = mail_html.body(arguments, "text")
                draft = m365.create_reply_draft(mail.mailbox, mail.graph_id, body, client=graph)
                return _ok({"mail_urn": str(mail.urn), "draft": True, **draft})
            if name in ("forward_mail", "send_forward"):
                to, comment = arguments.get("to"), arguments.get("comment")
                try:
                    validate_email(to)
                except ValidationError:
                    return _error("Invalid recipient.")
                if not isinstance(comment, str):
                    return _error("Invalid comment.")
                body = mail_html.body(arguments, "comment")
                if name == "send_forward":
                    m365.send_forward(
                        mail.mailbox, mail.graph_id, to, body, attachments=files, client=graph
                    )
                    return _ok({"mail_urn": str(mail.urn), "to": to, "sent": True, **_names(files)})
                draft = m365.create_forward(mail.mailbox, mail.graph_id, to, body, client=graph)
                return _ok({"mail_urn": str(mail.urn), "to": to, "draft": True, **draft})
            if name == "trash_mail":
                new_id = m365.move_to_trash(mail.mailbox, mail.graph_id, client=graph)
                if new_id != mail.graph_id:
                    # Later actions on this mail (a category, a reply) need its new id.
                    mail.graph_id = new_id
                    mail.save(update_fields=["graph_id", "updated_at"])
                return _ok({"mail_urn": str(mail.urn), "trashed": True})
        except m365.GraphError as exc:
            return _error(f"Graph error {exc.status or exc.code}.")
        return _error("Unknown tool.")


def _edited_html(arguments: dict) -> str:
    edited = arguments.get("html")
    return mail_html.sanitize(edited) if isinstance(edited, str) and edited.strip() else ""


def _attachment(arguments: dict) -> m365.Attachment | ToolResult:
    """The file of ``draft_mail_with_file``; a Graph draft with an inline file must stay below
    ``JEEVES_MAIL_ATTACHMENT_MAX_BYTES`` (Graph refuses requests above about 3 MB)."""
    filename, raw = arguments.get("filename"), arguments.get("file")
    if not isinstance(filename, str) or not filename.strip() or len(filename) > 255:
        return _error("Invalid file name.")
    if not isinstance(raw, str) or not raw:
        return _error("No file.")
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return _error("File is not base64.")
    if not data:
        return _error("Empty file.")
    if len(data) > settings.JEEVES_MAIL_ATTACHMENT_MAX_BYTES:
        return _error("File too large for a mail draft.")
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return m365.Attachment(name=filename.strip(), content_type=content_type, data=data)


def _files(arguments: dict) -> list[m365.Attachment] | ToolResult:
    """The files a person attached to a mail before approving it (ADR 0098), already resolved
    to their bytes by the approval service. Together they must stay below
    ``JEEVES_MAIL_ATTACHMENT_MAX_BYTES``: Graph refuses a request above about 4 MB, and larger
    files would need an upload session."""
    items = arguments.get("attachments")
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > m365.MAIL_ATTACHMENTS_MAX:
        return _error("Invalid attachments.")
    files, total = [], 0
    for item in items:
        if not isinstance(item, dict):
            return _error("Invalid attachments.")
        attachment = _attachment({"filename": item.get("name"), "file": item.get("file")})
        if isinstance(attachment, ToolResult):
            return attachment
        total += len(attachment.data)
        files.append(attachment)
    if total > settings.JEEVES_MAIL_ATTACHMENT_MAX_BYTES:
        return _error("Attachments too large for one mail.")
    return files


def _names(files) -> dict:
    return {"attachments": [f.name for f in files]} if files else {}


def _ok(data: dict) -> ToolResult:
    return ToolResult(is_error=False, texts=[json.dumps(data)], structured=data)


def _error(message: str) -> ToolResult:
    return ToolResult(is_error=True, texts=[message])
