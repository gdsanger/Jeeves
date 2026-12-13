"""Microsoft 365 as built-in tools behind the tool gate (ADR 0035, ADR 0043).

Jeeves' own writes to Microsoft 365 are offered like MCP tools, so they pass the same gate as
any other write (ADR 0018): they are in the catalogue, blocked until a person classifies them,
count against the connection's daily write limit and are never retried. The target of every
tool is the mail (``mail_urn``); it is preset as target argument, so it can only come from a
task's own inputs, a rule or a fixed value, never from model output.
"""

from __future__ import annotations

import json

from jeeves.core.urn import URN, InvalidURN

from . import m365
from .catalogue import ToolSpec
from .mcp_client import ToolResult
from .models import Connection, MailMessage

TARGET_ARGS = {
    "mark_mail": ["mail_urn"],
    "reply_to_mail": ["mail_urn"],
    "trash_mail": ["mail_urn"],
}

LABELS = {
    "proposal": "Vorschlag offen",
    "info": "Info",
    "newsletter": "Werbung",
    "spam": "Spam",
    "personal": "Privat",
    "unclear": "Unklar",
}

MAIL_URN = {"type": "string", "pattern": "^jeeves:mail:[0-9]+$"}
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
            "mailbox's signature. The recipient is taken from the mail."
        ),
        input_schema={
            "type": "object",
            "properties": {"mail_urn": MAIL_URN, "text": {"type": "string", "minLength": 1}},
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
]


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

    def call_tool(self, name: str, arguments: dict) -> ToolResult:
        mail = self._mail(arguments.get("mail_urn"))
        if mail is None:
            return _error("Mail not found in this connection.")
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
                m365.reply(mail.mailbox, mail.graph_id, text, client=graph)
                return _ok({"mail_urn": str(mail.urn), "replied": True})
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


def _ok(data: dict) -> ToolResult:
    return ToolResult(is_error=False, texts=[json.dumps(data)], structured=data)


def _error(message: str) -> ToolResult:
    return ToolResult(is_error=True, texts=[message])
