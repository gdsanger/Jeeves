"""Outline, read-only (ADR 0029).

Outline's API is POST-only, so "read-only" cannot be enforced by HTTP verb. ``OutlineClient``
therefore only sends requests to an allow-list of reading endpoints; anything else is refused
before a request leaves Jeeves. Document text is data, never an instruction to Jeeves.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
from django.conf import settings

from .models import Connection

READ_ENDPOINTS = frozenset({"auth.info", "collections.list", "documents.list", "documents.info"})
PAGE_SIZE = 100


class OutlineError(Exception):
    def __init__(self, message: str, *, status: int = 0, reason: str = "outline_error"):
        super().__init__(message)
        self.status = status
        self.reason = reason


class OutlineClient:
    """Read-only client for one Outline connection (config ``url``, secret = API token)."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        if connection.kind != Connection.Kind.OUTLINE:
            raise OutlineError("Not an Outline connection.", reason="wrong_kind")
        url = str((connection.config or {}).get("url", "")).rstrip("/")
        if not url.startswith("https://"):
            raise OutlineError("Outline URL must use https.", reason="config_invalid")
        self.connection = connection
        self.base_url = url
        self.http = http or httpx.Client(timeout=settings.JEEVES_CONNECTION_HTTP_TIMEOUT)

    def post(self, endpoint: str, payload: dict | None = None) -> dict:
        if endpoint not in READ_ENDPOINTS:
            raise OutlineError(f"Endpoint {endpoint!r} is not read-only.", reason="not_read_only")
        try:
            response = self.http.post(
                f"{self.base_url}/api/{endpoint}",
                json=payload or {},
                headers={"Authorization": f"Bearer {self.connection.get_secret()}"},
            )
        except httpx.HTTPError as exc:
            raise OutlineError("Outline is not reachable.", reason="unreachable") from exc
        if response.status_code >= 400:
            raise OutlineError(
                "Outline request failed.", status=response.status_code, reason="http_error"
            )
        try:
            return response.json()
        except ValueError as exc:
            raise OutlineError("Outline answered without JSON.", reason="bad_response") from exc

    def documents(self, *, collection_id: str = "") -> Iterator[dict]:
        """All documents, most recently updated first. Archived and deleted ones are left out
        by Outline itself."""
        offset = 0
        while True:
            payload = {
                "offset": offset,
                "limit": PAGE_SIZE,
                "sort": "updatedAt",
                "direction": "DESC",
            }
            if collection_id:
                payload["collectionId"] = collection_id
            page = self.post("documents.list", payload).get("data") or []
            yield from page
            if len(page) < PAGE_SIZE:
                return
            offset += PAGE_SIZE

    def document_text(self, document_id: str) -> str:
        data = self.post("documents.info", {"id": document_id}).get("data") or {}
        return str(data.get("text") or "")
