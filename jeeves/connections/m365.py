"""Microsoft 365, read-only (ADR 0019).

App-only access to Microsoft Graph with client credentials. ``GraphClient`` only knows GET:
writing to Microsoft 365 is not possible through this module. Mail content is data, never an
instruction to Jeeves.

Mailboxes are read with delta queries. The first sync of a mailbox is a baseline: it walks the
current state and discards it, so Jeeves only sees mail that arrives afterwards ("from now on").
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

import httpx
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jeeves.audit import service as audit

from .models import Connection, Mailbox

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
MESSAGE_FIELDS = (
    "subject,from,receivedDateTime,hasAttachments,internetMessageId,conversationId,isRead"
)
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


class GraphClient:
    """Read-only Graph client. Deliberately has no POST/PATCH/DELETE for Graph resources."""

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
            raise GraphError("Token request failed.", status=response.status_code)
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
        url = f"/users/{mailbox.address}/mailFolders/{mailbox.folder}/messages/delta"
        headers, delta = _walk(client, url, {"$select": MESSAGE_FIELDS}, keep=False)
        mailbox.baseline_at = timezone.now()
    else:
        headers, delta = _walk(client, mailbox.delta_link, None, keep=True)
    mailbox.delta_link = delta
    mailbox.last_sync_at = timezone.now()
    mailbox.save(update_fields=["delta_link", "baseline_at", "last_sync_at"])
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
