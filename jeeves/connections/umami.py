"""Umami (web analytics of the person's own website), read-only (ADR 0143).

``UmamiClient`` sends only ``GET`` requests to an allow-list of reading paths of one website;
anything else is refused before a request leaves Jeeves. The API key is the connection's
encrypted secret and travels only in the ``Authorization`` header. Umami counts without cookies
and Jeeves asks for totals only, never for single sessions or visitors.

Connection config: ``url`` (where Umami itself runs, not the tracker's address on the website)
and ``website_id``. Umami often runs next to Jeeves without TLS, so plain ``http`` is accepted
for a host that is clearly local, and only there.
"""

from __future__ import annotations

import ipaddress
import re
import uuid
from datetime import datetime
from urllib.parse import urlsplit

import httpx

from .models import Connection

TIMEOUT = 10
# Paths below ``/api/websites/<website id>``.
READ_PATHS = frozenset({"", "/daterange", "/stats", "/metrics"})
LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa")
DOMAIN = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


class UmamiError(Exception):
    def __init__(self, message: str, *, status: int = 0, reason: str = "umami_error"):
        super().__init__(message)
        self.status = status
        self.reason = reason


def _is_local(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A name without a dot is a container or a machine of the own network.
        return bool(host) and ("." not in host or host.endswith(LOCAL_SUFFIXES))
    return address.is_private or address.is_loopback


def base_url(value) -> str:
    """The configured address, checked: ``https``, or ``http`` for a local host."""
    invalid = UmamiError("The Umami address is not valid.", reason="config_invalid")
    url = str(value or "").strip().rstrip("/")
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        _port = parts.port
    except ValueError as exc:
        raise invalid from exc
    if not host or parts.username or parts.password or parts.query or parts.fragment:
        raise invalid
    if parts.scheme != "https" and not (parts.scheme == "http" and _is_local(host)):
        raise invalid
    return url


def _count(value) -> int:
    """A total as a whole number. Umami sends large ones as text."""
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise UmamiError("Umami sent no number.", reason="bad_response") from exc
    if isinstance(value, bool) or number < 0:
        raise UmamiError("Umami sent no number.", reason="bad_response")
    return number


class UmamiClient:
    """Read-only client for the website of one Umami connection."""

    def __init__(self, connection: Connection, http: httpx.Client | None = None):
        if connection.kind != Connection.Kind.UMAMI:
            raise UmamiError("Not an Umami connection.", reason="wrong_kind")
        config = connection.config or {}
        try:
            self.website_id = str(uuid.UUID(str(config.get("website_id") or "")))
        except ValueError as exc:
            raise UmamiError("The website id is not valid.", reason="config_invalid") from exc
        if not connection.has_secret:
            raise UmamiError("The Umami connection has no API key.", reason="config_invalid")
        self.base_url = base_url(config.get("url"))
        self.connection = connection
        self.http = http or httpx.Client(timeout=TIMEOUT)

    def get(self, path: str = "", params: dict | None = None):
        if path not in READ_PATHS:
            raise UmamiError(f"Path {path!r} is not read-only.", reason="not_read_only")
        try:
            response = self.http.get(
                f"{self.base_url}/api/websites/{self.website_id}{path}",
                params=params or {},
                headers={
                    "Authorization": f"Bearer {self.connection.get_secret()}",
                    "Accept": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            raise UmamiError("Umami is not reachable.", reason="unreachable") from exc
        code = response.status_code
        if code in (401, 403):
            raise UmamiError("Umami refused the API key.", status=code, reason="forbidden")
        if code == 404:
            raise UmamiError("Not found in Umami.", status=code, reason="not_found")
        if code != 200:
            raise UmamiError("Umami request failed.", status=code, reason="http_error")
        try:
            return response.json()
        except ValueError as exc:
            raise UmamiError("Umami answered without JSON.", reason="bad_response") from exc

    def _object(self, path: str = "", params: dict | None = None) -> dict:
        data = self.get(path, params)
        if not isinstance(data, dict):
            raise UmamiError("Unexpected answer from Umami.", reason="bad_response")
        return data

    def domain(self) -> str:
        """The website's domain as entered in Umami, or ``""`` if it is not a plain domain."""
        domain = str(self._object().get("domain") or "").lower()
        return domain if DOMAIN.fullmatch(domain) else ""

    def counting_since(self) -> datetime | None:
        """When the first visit was recorded; ``None`` if there is none yet."""
        value = self._object("/daterange").get("startDate")
        if not value:
            return None
        try:
            since = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise UmamiError("Umami sent no date.", reason="bad_response") from exc
        if since.tzinfo is None:
            raise UmamiError("Umami sent no time zone.", reason="bad_response")
        return since

    @staticmethod
    def _period(start: datetime, end: datetime) -> dict:
        """``end`` is exclusive; Umami includes both ends (milliseconds)."""
        return {"startAt": int(start.timestamp() * 1000), "endAt": int(end.timestamp() * 1000) - 1}

    def stats(self, start: datetime, end: datetime) -> dict:
        data = self._object("/stats", self._period(start, end))
        return {key: _count(data.get(key)) for key in ("visitors", "visits", "pageviews")}

    def metrics(
        self, kind: str, start: datetime, end: datetime, *, limit: int, **filters
    ) -> list[tuple[str, int]]:
        """Visitors per value of ``kind`` (``path``, ``referrer``, ``utmCampaign``), most first."""
        rows = self.get(
            "/metrics", {"type": kind, "limit": limit, **filters, **self._period(start, end)}
        )
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UmamiError("Unexpected answer from Umami.", reason="bad_response")
        return [(str(row["x"])[:300], _count(row.get("y"))) for row in rows[:limit] if row.get("x")]
