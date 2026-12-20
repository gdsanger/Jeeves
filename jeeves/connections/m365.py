"""Microsoft 365 (ADR 0019, ADR 0035, ADR 0043, ADR 0049, ADR 0055).

App-only access to Microsoft Graph with client credentials. Reading uses GET. Writing is
limited to an allow-list (ADR 0035, ADR 0043, ADR 0055): setting Jeeves' categories on a mail
(and adding Jeeves' own categories to the master list), replying to a mail, moving a mail to
Deleted Items, saving a new mail to one recipient as a draft (with at most one file, ADR 0056)
and saving a forward of a mail to one recipient or a reply to its sender as a draft (ADR 0056).
Nothing else can be written, deleted or sent through this module; nothing is ever
hard-deleted; the reply goes to the original sender, which Graph takes from the mail itself.
A draft stays in the Drafts folder: sending it is Christian's click in Outlook, never Jeeves'.
All are reached only through the tool gate (``jeeves.connections.m365_tools``). Mail content
is data, never an instruction to Jeeves.

Mailboxes are read with delta queries. The first sync of a mailbox is a baseline: it asks only
for mail received from now on (``$filter=receivedDateTime ge <now>``, the one filter Graph
supports on message delta and keeps in the delta link) and discards it, so Jeeves only sees mail
that arrives afterwards. Walking the whole folder instead takes one request per 100 mails and
outlasts the short cluster timeout on a large inbox; the baseline was then never stored.

Sent Items are read too (ADR 0079): headers by delta (with the same baseline) and a mail's own
new text (``uniqueBody``), so that a mail waiting for an answer can be followed up. The
follow-up is the one further write: a reply in that mail's thread to its one recipient
(``reply_to_one``), sent only after a person approved it.

Calendars are only read (ADR 0049): ``list_events`` asks ``calendarView`` for the occurrences in
a time window, with a field list that leaves out the body and the attendees.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import quote

import httpx
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jeeves.audit import service as audit

from . import mail_html
from .models import Connection, Mailbox

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
MESSAGE_FIELDS = (
    "subject,from,receivedDateTime,hasAttachments,internetMessageId,conversationId,isRead"
)
SENT_FIELDS = "subject,toRecipients,sentDateTime,internetMessageId,conversationId"
SENT_FOLDER = "sentitems"
PAGE_SIZE = 100


class GraphError(Exception):
    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


class DeltaExpired(GraphError):
    """The stored delta link is no longer valid. A person decides how to resume."""


@dataclass(frozen=True)
class MailHeader:
    graph_id: str
    removed: bool = False
    subject: str = ""
    sender: str = ""
    received_at: datetime | None = None
    has_attachments: bool = False
    internet_message_id: str = ""
    conversation_id: str = ""


@dataclass(frozen=True)
class SentHeader:
    """A mail in Sent Items (ADR 0079): who it went to, when, in which thread."""

    graph_id: str
    removed: bool = False
    subject: str = ""
    to: tuple[tuple[str, str], ...] = ()  # (address, name) of each To recipient
    sent_at: datetime | None = None
    internet_message_id: str = ""
    conversation_id: str = ""


# The only writes Jeeves may send to Graph (ADR 0035): method, path pattern, allowed body keys.
log = logging.getLogger(__name__)

JEEVES_CATEGORY = "Jeeves"
TRASH_FOLDER = "deleteditems"
CATEGORY_COLOR = "preset9"
# Files a person may attach to one mail before approving it (ADR 0098).
MAIL_ATTACHMENTS_MAX = 10


def _own_category(body: dict) -> bool:
    name = body.get("displayName")
    return (
        set(body) <= {"displayName", "color"}
        and isinstance(name, str)
        and (name == JEEVES_CATEGORY or name.startswith(JEEVES_CATEGORY + ": "))
    )


def _one_recipient(recipients) -> bool:
    if not isinstance(recipients, list) or len(recipients) != 1:
        return False
    address = recipients[0].get("emailAddress") if isinstance(recipients[0], dict) else None
    return (
        set(recipients[0]) == {"emailAddress"}
        and isinstance(address, dict)
        and set(address) <= {"address", "name"}
        and isinstance(address.get("address"), str)
        and "@" in address["address"]
    )


def _one_file(attachments) -> bool:
    """Exactly one file attachment with name, type and bytes (ADR 0056)."""
    if not isinstance(attachments, list) or len(attachments) != 1:
        return False
    item = attachments[0]
    return (
        isinstance(item, dict)
        and set(item) == {"@odata.type", "name", "contentType", "contentBytes"}
        and item["@odata.type"] == "#microsoft.graph.fileAttachment"
        and all(isinstance(item[k], str) and item[k] for k in ("name", "contentBytes"))
    )


def _files(attachments) -> bool:
    """One to ``MAIL_ATTACHMENTS_MAX`` file attachments, each with name, type and bytes: what a
    person attached to a mail before approving it (ADR 0098)."""
    return (
        isinstance(attachments, list)
        and 1 <= len(attachments) <= MAIL_ATTACHMENTS_MAX
        and all(_one_file([item]) for item in attachments)
    )


def _draft_to_one(body: dict) -> bool:
    """A new mail to exactly one recipient, plain text or (edited by a person, sanitized) HTML
    (ADR 0073). ``POST /users/{id}/messages`` only saves it in Drafts; no copy, no Bcc, no send
    flag (ADR 0055). At most one file attached (ADR 0056)."""
    recipients = body.get("toRecipients")
    content = body.get("body")
    keys = {"subject", "body", "toRecipients"}
    if "attachments" in body:
        if not _one_file(body["attachments"]):
            return False
        keys = keys | {"attachments"}
    if set(body) != keys or not isinstance(body["subject"], str):
        return False
    if not isinstance(content, dict) or set(content) != {"contentType", "content"}:
        return False
    if content["contentType"] not in {"Text", "HTML"} or not isinstance(content["content"], str):
        return False
    return _one_recipient(recipients)


def _forward_draft(body: dict) -> bool:
    """A forward of a mail to exactly one recipient: saved in Drafts (``createForward``, ADR
    0056) or, after a person approved it, sent (``/forward``, ADR 0074)."""
    return (
        set(body) == {"comment", "toRecipients"}
        and isinstance(body["comment"], str)
        and _one_recipient(body["toRecipients"])
    )


def _send_to_one(body: dict) -> bool:
    """A new mail to exactly one recipient, sent at once (``sendMail``, ADR 0074): the same
    message as a draft, always kept in Sent Items, with the files a person attached (ADR 0098).
    Only a proposal a person approved in the app reaches this write."""
    message = body.get("message")
    if not (
        set(body) == {"message", "saveToSentItems"}
        and body["saveToSentItems"] is True
        and isinstance(message, dict)
    ):
        return False
    if "attachments" in message:
        # Files a person attached on the proposal page (ADR 0098).
        rest = {k: v for k, v in message.items() if k != "attachments"}
        return _files(message["attachments"]) and _draft_to_one(rest)
    return _draft_to_one(message)


def _reply_to_one(body: dict) -> bool:
    """A reply in a mail's thread to exactly one recipient (ADR 0079): the follow-up on a mail
    Christian sent, which Graph would otherwise address to himself. No Cc, no file."""
    message = body.get("message")
    return (
        set(body) == {"comment", "message"}
        and isinstance(body["comment"], str)
        and isinstance(message, dict)
        and set(message) == {"toRecipients"}
        and _one_recipient(message["toRecipients"])
    )


def _with_files(body: dict, keys: set) -> bool:
    """A reply or forward sent at once with the files a person attached (ADR 0098): the usual
    body plus ``message`` holding nothing but ``attachments``."""
    message = body.get("message")
    return (
        set(body) == keys | {"message"}
        and isinstance(message, dict)
        and set(message) == {"attachments"}
        and _files(message["attachments"])
    )


def _reply_with_files(body: dict) -> bool:
    return _with_files(body, {"comment"}) and isinstance(body["comment"], str)


def _forward_with_files(body: dict) -> bool:
    if not _with_files(body, {"comment", "toRecipients"}):
        return False
    return _forward_draft({k: v for k, v in body.items() if k != "message"})


# (method, path, body check). Moving goes to Deleted Items only; nothing is ever hard-deleted.
WRITE_ALLOW_LIST = (
    ("PATCH", re.compile(r"^/users/[^/]+/messages/[^/]+$"), lambda b: set(b) <= {"categories"}),
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/reply$"), lambda b: set(b) <= {"comment"}),
    (
        "POST",
        re.compile(r"^/users/[^/]+/messages/[^/]+/move$"),
        lambda b: b == {"destinationId": TRASH_FOLDER},
    ),
    ("POST", re.compile(r"^/users/[^/]+/outlook/masterCategories$"), _own_category),
    ("POST", re.compile(r"^/users/[^/]+/messages$"), _draft_to_one),
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/createForward$"), _forward_draft),
    (
        "POST",
        re.compile(r"^/users/[^/]+/messages/[^/]+/createReply$"),
        lambda b: set(b) == {"comment"} and isinstance(b["comment"], str),
    ),
    # Sent at once, only after a person approved the proposal (ADR 0074).
    ("POST", re.compile(r"^/users/[^/]+/sendMail$"), _send_to_one),
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/forward$"), _forward_draft),
    # A follow-up in the thread of a sent mail, after approval (ADR 0079).
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/reply$"), _reply_to_one),
    # A reply or forward with files a person attached, after approval (ADR 0098).
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/reply$"), _reply_with_files),
    ("POST", re.compile(r"^/users/[^/]+/messages/[^/]+/forward$"), _forward_with_files),
)


class GraphClient:
    """Graph client: GET, plus the allow-listed writes in ``WRITE_ALLOW_LIST``."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        if connection.kind != Connection.Kind.M365:
            raise GraphError("Not a Microsoft 365 connection.")
        self.connection = connection
        self.http = http or httpx.Client(timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT)
        self._token = ""
        self._token_expires = 0.0

    def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        cfg = self.connection.config or {}
        try:
            response = self.http.post(
                TOKEN_URL.format(tenant=cfg["tenant_id"]),
                data={
                    "client_id": cfg["client_id"],
                    "client_secret": self.connection.get_secret(),
                    "scope": GRAPH_SCOPE,
                    "grant_type": "client_credentials",
                },
            )
        except KeyError as exc:
            raise GraphError(f"Missing config value {exc}.") from exc
        if response.status_code != 200:
            # Entra answers e.g. invalid_client / AADSTS7000215 (wrong secret) or AADSTS90002
            # (unknown tenant). Only the codes are kept, never the description text.
            code = ""
            try:
                body = response.json()
                code = body.get("error", "")
                aadsts = re.search(r"AADSTS\d+", body.get("error_description", ""))
                if aadsts:
                    code = f"{code} {aadsts.group(0)}".strip()
            except ValueError:
                pass
            raise GraphError("Token request failed.", status=response.status_code, code=code)
        body = response.json()
        self._token = body["access_token"]
        self._token_expires = time.monotonic() + int(body.get("expires_in", 3600)) - 60
        return self._token

    def get(self, url: str, *, params: dict | None = None) -> dict:
        if not url.startswith("https://"):
            url = GRAPH_BASE + url
        if not url.startswith(GRAPH_BASE + "/"):
            raise GraphError("Refusing to send the token outside Microsoft Graph.")
        response = self.http.get(
            url,
            params=params,
            headers={
                "Authorization": f"Bearer {self._access_token()}",
                "Prefer": f"odata.maxpagesize={PAGE_SIZE}",
            },
        )
        if response.status_code >= 400:
            code = ""
            try:
                code = response.json().get("error", {}).get("code", "")
            except ValueError:
                pass
            if response.status_code == 410 or code in ("SyncStateNotFound", "syncStateNotFound"):
                raise DeltaExpired("Delta link expired.", status=response.status_code, code=code)
            raise GraphError("Graph request failed.", status=response.status_code, code=code)
        return response.json()

    def write(self, method: str, path: str, body: dict) -> dict:
        """One allow-listed write; anything else is refused before a request is made.

        Never retried: a write that may have reached Graph is not sent again."""
        for allowed_method, pattern, check in WRITE_ALLOW_LIST:
            if method == allowed_method and pattern.match(path) and check(body):
                break
        else:
            raise GraphError("Write not on the allow-list.", code="write_refused")
        response = self.http.request(
            method,
            GRAPH_BASE + path,
            json=body,
            headers={"Authorization": f"Bearer {self._access_token()}"},
        )
        if response.status_code >= 400:
            code = ""
            try:
                code = response.json().get("error", {}).get("code", "")
            except ValueError:
                pass
            raise GraphError("Graph write failed.", status=response.status_code, code=code)
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()


def _header(item: dict) -> MailHeader:
    if "@removed" in item:
        return MailHeader(graph_id=item["id"], removed=True)
    sender = ((item.get("from") or {}).get("emailAddress") or {}).get("address", "")
    received = item.get("receivedDateTime")
    return MailHeader(
        graph_id=item["id"],
        subject=item.get("subject") or "",
        sender=sender,
        received_at=parse_datetime(received) if received else None,
        has_attachments=bool(item.get("hasAttachments")),
        internet_message_id=item.get("internetMessageId") or "",
        conversation_id=item.get("conversationId") or "",
    )


def _walk(client: GraphClient, url: str, params: dict | None, keep: bool):
    headers: list[MailHeader] = []
    while True:
        page = client.get(url, params=params)
        if keep:
            headers.extend(_header(item) for item in page.get("value", []))
        if "@odata.nextLink" in page:
            url, params = page["@odata.nextLink"], None
            continue
        delta = page.get("@odata.deltaLink")
        if not delta:
            raise GraphError("Delta response without nextLink or deltaLink.")
        return headers, delta


def sync_mailbox(mailbox: Mailbox, *, on_behalf_of, client: GraphClient | None = None):
    """Return headers of mail that arrived since the last sync.

    The first call only sets the baseline and returns an empty list.
    """
    client = client or GraphClient(mailbox.connection)
    baseline = not mailbox.delta_link
    if baseline:
        now = timezone.now()
        url = f"/users/{mailbox.address}/mailFolders/{mailbox.folder}/messages/delta"
        params = {
            "$select": MESSAGE_FIELDS,
            "$filter": f"receivedDateTime ge {now.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        }
        headers, delta = _walk(client, url, params, keep=False)
        mailbox.baseline_at = now
    else:
        headers, delta = _walk(client, mailbox.delta_link, None, keep=True)
    mailbox.delta_link = delta
    mailbox.last_sync_at = timezone.now()
    mailbox.sync_error, mailbox.sync_error_at = "", None
    mailbox.save(
        update_fields=["delta_link", "baseline_at", "last_sync_at", "sync_error", "sync_error_at"]
    )
    audit.record(
        action="connections.mailbox_synced",
        on_behalf_of=on_behalf_of,
        object_urn=mailbox.connection.urn,
        details={
            "mailbox_id": mailbox.pk,
            "baseline": baseline,
            "new": sum(1 for h in headers if not h.removed),
            "removed": sum(1 for h in headers if h.removed),
        },
    )
    return headers


def _sent_header(item: dict) -> SentHeader:
    if "@removed" in item:
        return SentHeader(graph_id=item["id"], removed=True)
    to = []
    for recipient in item.get("toRecipients") or []:
        address = (recipient.get("emailAddress") or {}) if isinstance(recipient, dict) else {}
        if isinstance(address.get("address"), str) and address["address"].strip():
            to.append((address["address"].strip(), str(address.get("name") or "").strip()))
    sent = item.get("sentDateTime")
    return SentHeader(
        graph_id=item["id"],
        subject=item.get("subject") or "",
        to=tuple(to),
        sent_at=parse_datetime(sent) if sent else None,
        internet_message_id=item.get("internetMessageId") or "",
        conversation_id=item.get("conversationId") or "",
    )


def sync_sent(mailbox: Mailbox, *, client: GraphClient | None = None) -> list[SentHeader]:
    """Headers of mail sent from the mailbox's address since the last call (ADR 0079).

    Like ``sync_mailbox``, the first call is a baseline: only mail sent from now on is seen.
    Sent Items stores the send time as ``receivedDateTime``, the one filter message delta
    supports."""
    client = client or GraphClient(mailbox.connection)
    baseline = not mailbox.sent_delta_link
    if baseline:
        now = timezone.now()
        url = f"/users/{mailbox.address}/mailFolders/{SENT_FOLDER}/messages/delta"
        params = {
            "$select": SENT_FIELDS,
            "$filter": f"receivedDateTime ge {now.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        }
        keep = False
        mailbox.sent_baseline_at = now
    else:
        url, params, keep = mailbox.sent_delta_link, None, True
    items: list[SentHeader] = []
    while True:
        page = client.get(url, params=params)
        if keep:
            items.extend(_sent_header(item) for item in page.get("value", []))
        if "@odata.nextLink" in page:
            url, params = page["@odata.nextLink"], None
            continue
        delta = page.get("@odata.deltaLink")
        if not delta:
            raise GraphError("Delta response without nextLink or deltaLink.")
        break
    mailbox.sent_delta_link = delta
    mailbox.sent_sync_error = ""
    mailbox.save(update_fields=["sent_delta_link", "sent_baseline_at", "sent_sync_error"])
    return items


def fetch_own_text(mailbox: Mailbox, graph_id: str, *, client: GraphClient | None = None) -> str:
    """The new text of a mail without the quoted thread below it (Graph ``uniqueBody``), as
    plain text. Read only (ADR 0079)."""
    client = client or GraphClient(mailbox.connection)
    item = client.get(_message_path(mailbox, graph_id), params={"$select": "uniqueBody"})
    body = item.get("uniqueBody") or {}
    content = str(body.get("content") or "")
    if str(body.get("contentType", "")).lower() == "html":
        return html_to_text(content)
    return content.strip()


def reply_to_one(
    mailbox: Mailbox, graph_id: str, to: str, html: str, *, client: GraphClient | None = None
) -> None:
    """Reply in the thread of a mail to one recipient, sent at once, with the mailbox's
    signature (ADR 0079). For a mail Christian sent: Graph would address a plain reply to its
    sender, i.e. to himself."""
    client = client or GraphClient(mailbox.connection)
    client.write(
        "POST",
        _message_path(mailbox, graph_id) + "/reply",
        {
            "comment": _with_signature(mailbox, mail_html.sanitize(html)),
            "message": {"toRecipients": [{"emailAddress": {"address": to}}]},
        },
    )


@dataclass(frozen=True)
class Attachment:
    name: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class MailContent:
    to: list[str]
    cc: list[str]
    text: str
    attachments: list[Attachment]
    skipped_attachments: int = 0


class _TextExtractor(HTMLParser):
    """Plain text from a mail's HTML body: block tags become line breaks, scripts and styles
    are dropped. Good enough for prompts and search, not for display."""

    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "hr"}
    SKIP = {"script", "style", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts).replace("\xa0", " ")
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html or "")
    parser.close()
    return parser.text()


def _addresses(items) -> list[str]:
    return [
        (entry.get("emailAddress") or {}).get("address", "")
        for entry in items or []
        if (entry.get("emailAddress") or {}).get("address")
    ]


def fetch_message(
    mailbox: Mailbox, graph_id: str, *, client: GraphClient | None = None
) -> MailContent:
    """Body and file attachments of one mail, in a single GET (fits the job timeout).

    Inline images, item and reference attachments are skipped; so are files above
    ``max_bytes``. Nothing is changed in the mailbox.
    """
    client = client or GraphClient(mailbox.connection)
    data = client.get(
        _message_path(mailbox, graph_id),
        params={"$select": "toRecipients,ccRecipients,body", "$expand": "attachments"},
    )
    body = data.get("body") or {}
    content = body.get("content") or ""
    text = html_to_text(content) if body.get("contentType") == "html" else content.strip()
    attachments, skipped = [], 0
    for item in data.get("attachments") or []:
        if (
            item.get("@odata.type") != "#microsoft.graph.fileAttachment"
            or item.get("isInline")
            or not item.get("contentBytes")
        ):
            skipped += 1
            continue
        raw = base64.b64decode(item["contentBytes"])
        if not raw or len(raw) > settings.JEEVES_UPLOAD_MAX_BYTES:
            skipped += 1
            continue
        attachments.append(
            Attachment(
                name=(item.get("name") or "anhang")[:255],
                content_type=item.get("contentType") or "application/octet-stream",
                data=raw,
            )
        )
    return MailContent(
        to=_addresses(data.get("toRecipients")),
        cc=_addresses(data.get("ccRecipients")),
        text=text,
        attachments=attachments,
        skipped_attachments=skipped,
    )


def _message_path(mailbox: Mailbox, graph_id: str) -> str:
    return f"/users/{quote(mailbox.address, safe='@')}/messages/{quote(graph_id, safe='')}"


def ensure_categories(mailbox: Mailbox, names: list[str], *, client: GraphClient) -> bool:
    """Add Jeeves' own categories to the mailbox's master category list.

    Outlook shows a category on a mail only if the master list knows it (Outlook for Mac and the
    new Outlook show nothing at all otherwise). Needs ``MailboxSettings.ReadWrite``; without it
    this returns False and the mail is still categorised, just not visibly in every client.
    """
    path = f"/users/{quote(mailbox.address, safe='@')}/outlook/masterCategories"
    try:
        known = {c.get("displayName") for c in client.get(path).get("value", [])}
        for name in names:
            if name not in known:
                client.write("POST", path, {"displayName": name, "color": CATEGORY_COLOR})
    except GraphError as exc:
        log.warning(
            "Mailbox %s: master categories not updated (status %s, code %s)",
            mailbox.pk,
            exc.status,
            exc.code,
        )
        return False
    return True


def set_category(
    mailbox: Mailbox, graph_id: str, label: str, *, client: GraphClient | None = None
) -> list[str]:
    """Put ``Jeeves`` and ``Jeeves: <label>`` on a mail. Christian's own categories stay;
    earlier ``Jeeves: …`` labels are replaced."""
    client = client or GraphClient(mailbox.connection)
    ensure_categories(mailbox, [JEEVES_CATEGORY, f"Jeeves: {label}"], client=client)
    path = _message_path(mailbox, graph_id)
    current = client.get(path, params={"$select": "categories"}).get("categories") or []
    keep = [c for c in current if c != JEEVES_CATEGORY and not c.startswith("Jeeves: ")]
    categories = [*keep, JEEVES_CATEGORY, f"Jeeves: {label}"]
    client.write("PATCH", path, {"categories": categories})
    return categories


def move_to_trash(mailbox: Mailbox, graph_id: str, *, client: GraphClient | None = None) -> str:
    """Move a mail to Deleted Items (recoverable, never a hard delete). Returns the mail's new
    Graph id: Exchange gives a moved mail a new one."""
    client = client or GraphClient(mailbox.connection)
    moved = client.write(
        "POST", _message_path(mailbox, graph_id) + "/move", {"destinationId": TRASH_FOLDER}
    )
    return moved.get("id") or graph_id


def _with_signature(mailbox: Mailbox, html: str) -> str:
    """The body as Graph gets it: the (sanitized) HTML, then the mailbox's signature as HTML
    (``mail_html.signature``: plain text escaped, an HTML signature kept, 2026-12-16). Graph
    puts ``comment`` into the HTML body of a reply or forward, where plain line breaks would
    collapse into one paragraph (2026-12-14)."""
    signature = mail_html.signature(mailbox.signature)
    if not signature:
        return html
    return (html + "<br>\n<br>\n" if html else "") + signature


def reply(
    mailbox: Mailbox,
    graph_id: str,
    html: str,
    *,
    attachments: list[Attachment] | tuple = (),
    client: GraphClient | None = None,
):
    """Reply to the sender of a mail from its mailbox. Graph picks the recipient from the mail;
    the mailbox's signature is appended by code. ``html`` comes from ``mail_html.body``. Files a
    person attached go along in ``message`` (ADR 0098)."""
    client = client or GraphClient(mailbox.connection)
    body = {"comment": _with_signature(mailbox, mail_html.sanitize(html))}
    if attachments:
        body["message"] = {"attachments": _file_payload(attachments)}
    client.write("POST", _message_path(mailbox, graph_id) + "/reply", body)


def create_draft(
    mailbox: Mailbox,
    to: str,
    subject: str,
    text: str,
    *,
    html: str = "",
    attachment: Attachment | None = None,
    client: GraphClient | None = None,
) -> dict:
    """Save a new mail to one recipient in the mailbox's Drafts folder, with the mailbox's
    signature (ADR 0055) and at most one file (ADR 0056). Plain text, unless a person edited
    the body as HTML (ADR 0073). Never sent: Christian sends it from Outlook. Returns Graph's
    id and web link of the draft."""
    client = client or GraphClient(mailbox.connection)
    payload = {
        "subject": subject.strip(),
        "body": _message_body(mailbox, text, html),
        "toRecipients": [{"emailAddress": {"address": to}}],
    }
    if attachment is not None:
        payload["attachments"] = _file_payload([attachment])
    created = client.write("POST", f"/users/{quote(mailbox.address, safe='@')}/messages", payload)
    return {"id": created.get("id", ""), "web_link": created.get("webLink", "")}


def _file_payload(attachments) -> list[dict]:
    return [
        {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": attachment.name,
            "contentType": attachment.content_type,
            "contentBytes": base64.b64encode(attachment.data).decode(),
        }
        for attachment in attachments
    ]


def _message_body(mailbox: Mailbox, text: str, html: str) -> dict:
    """Plain text stays plain text, unless the body was edited as HTML or the signature is
    HTML: then the text is escaped into HTML, so the signature is not sent as source code."""
    if not html.strip() and mail_html.is_html(mailbox.signature):
        html = mail_html.from_text(text.strip())
    if html.strip():
        return {
            "contentType": "HTML",
            "content": _with_signature(mailbox, mail_html.sanitize(html)),
        }
    body = text.strip()
    if mailbox.signature.strip():
        body += "\n\n" + mailbox.signature.strip()
    return {"contentType": "Text", "content": body}


def send_mail(
    mailbox: Mailbox,
    to: str,
    subject: str,
    text: str,
    *,
    html: str = "",
    attachments: list[Attachment] | tuple = (),
    client: GraphClient | None = None,
) -> None:
    """Send a new mail to one recipient from the mailbox, with its signature, kept in Sent Items
    (ADR 0074). Same body as ``create_draft``; no copy, no Bcc. Files only as a person attached
    them before approving (ADR 0098)."""
    client = client or GraphClient(mailbox.connection)
    message = {
        "subject": subject.strip(),
        "body": _message_body(mailbox, text, html),
        "toRecipients": [{"emailAddress": {"address": to}}],
    }
    if attachments:
        message["attachments"] = _file_payload(attachments)
    client.write(
        "POST",
        f"/users/{quote(mailbox.address, safe='@')}/sendMail",
        {"message": message, "saveToSentItems": True},
    )


def send_forward(
    mailbox: Mailbox,
    graph_id: str,
    to: str,
    html: str,
    *,
    attachments: list[Attachment] | tuple = (),
    client: GraphClient | None = None,
) -> None:
    """Forward a mail (with its attachments) to one recipient at once, with the mailbox's
    signature after the comment (ADR 0074), plus the files a person attached (ADR 0098)."""
    client = client or GraphClient(mailbox.connection)
    body = {
        "comment": _with_signature(mailbox, mail_html.sanitize(html)),
        "toRecipients": [{"emailAddress": {"address": to}}],
    }
    if attachments:
        body["message"] = {"attachments": _file_payload(attachments)}
    client.write("POST", _message_path(mailbox, graph_id) + "/forward", body)


def create_forward(
    mailbox: Mailbox, graph_id: str, to: str, html: str, *, client: GraphClient | None = None
) -> dict:
    """Save a forward of a mail (with its attachments) to one recipient in the mailbox's Drafts
    folder, with the mailbox's signature after the comment (ADR 0056). Never sent."""
    client = client or GraphClient(mailbox.connection)
    created = client.write(
        "POST",
        _message_path(mailbox, graph_id) + "/createForward",
        {
            "comment": _with_signature(mailbox, mail_html.sanitize(html)),
            "toRecipients": [{"emailAddress": {"address": to}}],
        },
    )
    return {"id": created.get("id", ""), "web_link": created.get("webLink", "")}


def create_reply_draft(
    mailbox: Mailbox, graph_id: str, html: str, *, client: GraphClient | None = None
) -> dict:
    """Save a reply to the sender of a mail as a draft in its thread (``createReply``, ADR
    0056), with the mailbox's signature. Never sent: Christian sends it from Outlook."""
    client = client or GraphClient(mailbox.connection)
    created = client.write(
        "POST",
        _message_path(mailbox, graph_id) + "/createReply",
        {"comment": _with_signature(mailbox, mail_html.sanitize(html))},
    )
    return {"id": created.get("id", ""), "web_link": created.get("webLink", "")}


def web_link(
    mailbox: Mailbox,
    graph_id: str,
    internet_message_id: str = "",
    *,
    client: GraphClient | None = None,
) -> str:
    """Outlook on the web link of a mail, read from Graph (ADR 0056). If the stored id no
    longer resolves (the mail was moved in Outlook), the mail is looked up by its internet
    message id. Returns "" if it is not found."""
    client = client or GraphClient(mailbox.connection)
    try:
        return str(
            client.get(_message_path(mailbox, graph_id), params={"$select": "webLink"}).get(
                "webLink"
            )
            or ""
        )
    except GraphError as exc:
        if exc.status != 404 or not internet_message_id:
            raise
    escaped = internet_message_id.replace("'", "''")
    found = client.get(
        f"/users/{quote(mailbox.address, safe='@')}/messages",
        params={"$filter": f"internetMessageId eq '{escaped}'", "$select": "webLink", "$top": 1},
    ).get("value") or [{}]
    return str(found[0].get("webLink") or "")


EVENT_FIELDS = (
    "subject,start,end,isAllDay,isCancelled,location,showAs,sensitivity,webLink,onlineMeeting"
)
EVENT_PAGES_MAX = 3  # 300 occurrences: more than a few days ever hold; keeps the job short.


class CalendarEntries(list):
    """The occurrences read; ``truncated`` says Graph still had a next page (ADR 0113)."""

    truncated = False


@dataclass(frozen=True)
class CalendarEntry:
    graph_id: str
    subject: str
    start: datetime
    end: datetime
    all_day: bool
    location: str = ""
    show_as: str = ""
    private: bool = False
    web_link: str = ""
    join_url: str = ""


def _graph_time(value) -> datetime | None:
    """``{"dateTime": "2026-12-13T09:00:00.0000000", "timeZone": "UTC"}`` as aware UTC.

    ``calendarView`` answers in UTC unless a ``Prefer: outlook.timezone`` header says otherwise;
    Jeeves never sends one. Graph's seven fractional digits are cut to what Python reads."""
    if not isinstance(value, dict) or not isinstance(value.get("dateTime"), str):
        return None
    if (value.get("timeZone") or "UTC") != "UTC":
        return None
    raw = value["dateTime"]
    if "." in raw:
        head, frac = raw.split(".", 1)
        raw = f"{head}.{frac[:6]}"
    parsed = parse_datetime(raw)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _event(item: dict) -> CalendarEntry | None:
    """One occurrence of ``calendarView``; None for cancelled or unreadable ones."""
    graph_id = item.get("id")
    start, end = _graph_time(item.get("start")), _graph_time(item.get("end"))
    if not isinstance(graph_id, str) or not graph_id or start is None or end is None:
        return None
    if item.get("isCancelled"):
        return None
    location = (item.get("location") or {}).get("displayName") or ""
    meeting = item.get("onlineMeeting") or {}
    return CalendarEntry(
        graph_id=graph_id,
        subject=(item.get("subject") or "")[:300],
        start=start,
        end=end,
        all_day=bool(item.get("isAllDay")),
        location=str(location)[:200],
        show_as=str(item.get("showAs") or "")[:20],
        private=item.get("sensitivity") in ("private", "confidential"),
        web_link=str(item.get("webLink") or ""),
        join_url=str(meeting.get("joinUrl") or "") if isinstance(meeting, dict) else "",
    )


def list_events(
    connection: Connection,
    calendar: str,
    start: datetime,
    end: datetime,
    *,
    client: GraphClient | None = None,
) -> list[CalendarEntry]:
    """Occurrences (recurring series expanded) in the default calendar of ``calendar`` between
    ``start`` and ``end``. Read only; needs ``Calendars.Read`` (application) in the tenant."""
    client = client or GraphClient(connection)
    url = f"/users/{quote(calendar, safe='@')}/calendarView"
    params: dict | None = {
        "startDateTime": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endDateTime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "$select": EVENT_FIELDS,
        "$orderby": "start/dateTime",
    }
    entries = CalendarEntries()
    for _page in range(EVENT_PAGES_MAX):
        page = client.get(url, params=params)
        entries.extend(e for e in (_event(i) for i in page.get("value", [])) if e)
        url, params = page.get("@odata.nextLink"), None
        if not url:
            break
    else:
        entries.truncated = True  # Graph had more pages than one read takes (ADR 0113)
    return entries
