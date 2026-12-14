"""Web push to the person's own devices (ADR 0082). The one way Jeeves talks to a push service.

A browser that subscribes hands Jeeves an endpoint at its push service (Google, Apple,
Mozilla, Microsoft) and two keys. ``send`` encrypts a short JSON payload for that browser
(RFC 8291) and signs the request with Jeeves' own VAPID key (RFC 8292); the push service only
forwards bytes it cannot read.

There is no ``Connection`` row: the endpoint is given by the browser, Jeeves holds no
credentials of the push service, and its own private key lives only in the environment
(``JEEVES_VAPID_PRIVATE_KEY``), like the Sentry DSN. Because the endpoint comes from a request,
only hosts in ``JEEVES_PUSH_HOSTS`` are accepted, over https: no request goes to a host a
caller chose. A send is one HTTP call, never retried.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings

logger = logging.getLogger(__name__)

OK = "ok"
GONE = "gone"  # the browser dropped the subscription (404/410): forget it
FAILED = "failed"


class PushRefused(ValueError):
    """The subscription points somewhere Jeeves does not send to, or keys are malformed."""


@dataclass(frozen=True)
class Result:
    status: str
    code: int | None = None


def configured() -> bool:
    return bool(
        settings.JEEVES_VAPID_PUBLIC_KEY
        and settings.JEEVES_VAPID_PRIVATE_KEY
        and settings.JEEVES_VAPID_SUBJECT
    )


def public_key() -> str:
    return settings.JEEVES_VAPID_PUBLIC_KEY if configured() else ""


def _b64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    for allowed in settings.JEEVES_PUSH_HOSTS:
        allowed = allowed.lower().strip()
        if not allowed:
            continue
        if allowed.startswith("."):
            if host.endswith(allowed) and len(host) > len(allowed):
                return True
        elif host == allowed:
            return True
    return False


def check_subscription(endpoint: str, p256dh: str, auth: str) -> None:
    """Raise ``PushRefused`` unless this is an https endpoint of a known push service with
    keys of the right shape (P-256 point, 16-byte auth secret)."""
    if not isinstance(endpoint, str) or len(endpoint) > 1000:
        raise PushRefused("endpoint")
    parts = urlsplit(endpoint)
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.username:
        raise PushRefused("endpoint")
    if not host_allowed(parts.hostname or ""):
        raise PushRefused("host")
    try:
        key, secret = _b64(p256dh or ""), _b64(auth or "")
    except (ValueError, TypeError) as exc:
        raise PushRefused("keys") from exc
    if len(key) != 65 or key[0] != 4 or len(secret) != 16:
        raise PushRefused("keys")


def send(endpoint: str, p256dh: str, auth: str, payload: dict) -> Result:
    """Send one push to one device. Never raises for the push service's answer."""
    if not configured():
        return Result(FAILED)
    check_subscription(endpoint, p256dh, auth)
    from pywebpush import WebPushException, webpush

    try:
        response = webpush(
            subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=settings.JEEVES_VAPID_PRIVATE_KEY,
            vapid_claims={"sub": settings.JEEVES_VAPID_SUBJECT},
            ttl=settings.JEEVES_PUSH_TTL_SECONDS,
            timeout=settings.JEEVES_PUSH_HTTP_TIMEOUT,
            headers={"Urgency": "normal"},
        )
    except WebPushException as exc:
        code = getattr(exc.response, "status_code", None)
        if code in (404, 410):
            return Result(GONE, code)
        # Host only: the endpoint path identifies the device.
        logger.warning("Push to %s failed: %s", urlsplit(endpoint).hostname, code)
        return Result(FAILED, code)
    except Exception:  # network errors, timeouts; a push is never retried
        logger.warning("Push to %s failed", urlsplit(endpoint).hostname, exc_info=True)
        return Result(FAILED)
    return Result(OK, getattr(response, "status_code", None))


def generate_keys() -> tuple[str, str]:
    """A new VAPID key pair as (public, private), both base64url without padding: the public
    key as the uncompressed P-256 point the browser needs, the private key as its raw 32 bytes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    private = key.private_numbers().private_value.to_bytes(32, "big")

    def enc(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return enc(public), enc(private)
