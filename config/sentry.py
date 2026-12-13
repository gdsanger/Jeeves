"""Error reporting to Sentry (ADR 0039).

Sentry is off unless ``SENTRY_DSN`` is set; the DSN lives in the environment
(``/etc/jeeves/jeeves.env``), never in the repository. Web and worker both load the
settings, so both report.

Privacy follows the audit rule "metadata only": Jeeves handles mail bodies, prompts,
model results and file text, and none of that may leave the box through an error report.
Hence no personal data, no request bodies or headers, no query strings, no model or MCP
inputs and outputs, no local variables in stack frames, and no
HTTP breadcrumbs (their URLs carry mailbox addresses and delta tokens). Anything a
future SDK version adds is cut again by ``before_send``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

# Breadcrumb categories whose data can carry URLs with addresses or tokens.
_DROPPED_BREADCRUMB_CATEGORIES = frozenset({"httplib", "http", "subprocess"})


# django-q2 reports a failed task as one pre-formatted (and translated) ERROR log line from
# its monitor process: "Failed '<func>' (<task name>) - <error> : <traceback>". The task name
# is random, so without a fingerprint every failure would open its own issue.
_DJANGO_Q_LOGGER = "django-q"
_QUOTED_FUNC = re.compile(r"'([^']+)'")


def _group_django_q_failure(event: dict[str, Any]) -> None:
    if event.get("logger") != _DJANGO_Q_LOGGER:
        return
    message = (event.get("logentry") or {}).get("message") or ""
    match = _QUOTED_FUNC.search(message)
    if match:
        event["fingerprint"] = ["django-q-task-failed", match.group(1)]


def scrub_event(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any]:
    """Remove request payloads, user data and frame variables from an event."""
    request = event.get("request")
    if isinstance(request, dict):
        for key in ("data", "cookies", "query_string", "env"):
            request.pop(key, None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {
                k: v
                for k, v in headers.items()
                if k.lower() not in {"authorization", "cookie", "x-csrftoken"}
            }
    event.pop("user", None)
    for exception in (event.get("exception") or {}).get("values") or []:
        for frame in (exception.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
    for thread in (event.get("threads") or {}).get("values") or []:
        for frame in (thread.get("stacktrace") or {}).get("frames") or []:
            frame.pop("vars", None)
    _group_django_q_failure(event)
    return event


def drop_breadcrumb(
    crumb: dict[str, Any], hint: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Drop breadcrumbs that record outgoing HTTP calls or subprocesses."""
    if crumb.get("category") in _DROPPED_BREADCRUMB_CATEGORIES:
        return None
    return crumb


DATA_COLLECTION: dict[str, Any] = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}


def sentry_options(*, environment: str, release: str, traces_sample_rate: float) -> dict:
    """Client options without the DSN; also used by the tests with a capturing transport."""
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    return {
        "environment": environment,
        "release": None if release in ("", "unknown") else release,
        "integrations": [
            DjangoIntegration(),
            # ERROR records become events: that is how failed django-q2 tasks arrive (their
            # monitor logs them, grouped in scrub_event). WARNING and above also go to Sentry
            # Logs; Jeeves' logs are metadata only (CLAUDE.md), INFO would only cost quota.
            LoggingIntegration(
                level=logging.WARNING, event_level=logging.ERROR, breadcrumb_level=logging.INFO
            ),
        ],
        # sentry-sdk 3 collects everything by default, generative-AI prompts and results
        # included. Every category that could carry content is switched off explicitly.
        "data_collection": DATA_COLLECTION,
        "max_request_body_size": "never",
        "traces_sample_rate": traces_sample_rate,
        "before_send": scrub_event,
        "before_breadcrumb": drop_breadcrumb,
        "_experiments": {"agent_setup_complete": True},
    }


def init_sentry(dsn: str, *, environment: str, release: str, traces_sample_rate: float) -> bool:
    """Initialise the Sentry SDK. Returns False (and does nothing) without a DSN."""
    if not dsn:
        return False

    import sentry_sdk

    sentry_sdk.init(
        dsn=dsn,
        **sentry_options(
            environment=environment, release=release, traces_sample_rate=traces_sample_rate
        ),
    )
    return True
