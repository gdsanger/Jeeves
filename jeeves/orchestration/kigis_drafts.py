"""Look at a KiGis invoice draft and send it after approval (ADR 0058).

A ``kigis-drafts`` notice (``jeeves.orchestration.notices``, ADR 0054) points to an outgoing
invoice that is still a draft. From the notice the person can

- open the **preview**: on the click, code calls KiGis' ``beleg_vorschau`` (classified *read*)
  for the notice's document id and redirects to the short-lived link KiGis returns. The link is
  never stored; KiGis renders the draft with a watermark.
- **prepare sending**: code reads the document with ``beleg_abrufen`` (classified *read*) and
  creates one proposal with one declared action, ``beleg_senden(beleg_id, bestaetigt=true)``
  (classified *write*). KiGis finalises the draft (number, final PDF) and mails it to the
  recipients it keeps for the customer; Jeeves passes no recipient. Subject and cover text
  are KiGis' own suggestion; the person edits them right on the proposal page and approves
  with what they left there (``approve_and_send``, ADR 0059).

No model call. The category is always C: sending an invoice cannot be undone, so no rule may
lower it. The document id comes from the notice, never from a model. One open proposal per
draft; while it is open, approved or executed, the notice steps back (one entry under
"Braucht dich"). A rejected or failed proposal brings the notice back.
"""

from __future__ import annotations

import json
import logging

from django.db import transaction

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.connections.mcp_client import McpError, ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.rules.engine import Facts, decide

from .models import Notice
from .notices import KIGIS_SEND_HOLDING, KIGIS_SEND_SKILL, KIGIS_UUID_RE, _link, _text
from .service import OfferError

logger = logging.getLogger(__name__)

SOURCE = "kigis-drafts"
SKILL = KIGIS_SEND_SKILL
CONNECTION = "kigis"
PREVIEW_TOOL = "beleg_vorschau"
READ_TOOL = "beleg_abrufen"
SEND_TOOL = "beleg_senden"
CATEGORY = "C"
HOLDING = KIGIS_SEND_HOLDING
# KiGis answers with a presigned S3 URL: signature, content type and file name are part of the
# query, so it is longer than a stored notice URL. It is only redirected to, never stored.
PREVIEW_LINK_MAX = 4000


def _tool_ready(connection: Connection, name: str, classification: str) -> bool:
    tool = Tool.objects.filter(connection=connection, name=name).first()
    return bool(tool and tool.is_callable and tool.classification == classification)


def _connection(*tools: tuple[str, str]) -> Connection:
    connection = Connection.objects.filter(slug=CONNECTION, enabled=True).first()
    if connection is None:
        raise OfferError("Die KiGis-Verbindung ist nicht aktiv.", reason="no_connection")
    for name, classification in tools:
        if not _tool_ready(connection, name, classification):
            raise OfferError(
                f"Das KiGis-Werkzeug {name} ist nicht eingestuft.", reason="tool_not_classified"
            )
    return connection


def _draft_id(notice: Notice) -> str:
    if notice.source != SOURCE or not KIGIS_UUID_RE.match(notice.key or ""):
        raise OfferError("Kein Hinweis auf einen KiGis-Rechnungsentwurf.", reason="not_draft")
    if notice.resolved_at is not None:
        raise OfferError("Der Beleg ist in KiGis kein Entwurf mehr.", reason="resolved")
    return notice.key


def _answer(result: ToolResult) -> dict:
    """The object a KiGis tool returned: structured result first, else a JSON text block."""
    if isinstance(result.structured, dict):
        inner = result.structured.get("result")
        return inner if isinstance(inner, dict) else result.structured
    for text in result.texts:
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _read(connection: Connection, tool: str, beleg_id: str, *, by_user) -> dict:
    try:
        result = call_tool(connection, tool, {"beleg_id": beleg_id}, on_behalf_of=by_user)
    except (McpError, ToolRefused) as exc:
        logger.warning("KiGis %s failed: %s", tool, type(exc).__name__)
        raise OfferError("KiGis hat nicht geantwortet.", reason="kigis_failed") from None
    if result.is_error:
        message = _text(" ".join(result.texts), 300)
        raise OfferError(message or "KiGis meldet einen Fehler.", reason="kigis_error")
    return _answer(result)


def preview_url(notice: Notice, *, by_user) -> str:
    """A fresh preview link for the draft (KiGis' watermarked PDF), only on the person's click."""
    beleg_id = _draft_id(notice)
    connection = _connection((PREVIEW_TOOL, Tool.Classification.READ))
    answer = _read(connection, PREVIEW_TOOL, beleg_id, by_user=by_user)
    url = _link(answer.get("link"), PREVIEW_LINK_MAX)
    if not url:
        raise OfferError("KiGis hat keinen Vorschau-Link geliefert.", reason="no_preview")
    return url


def _addresses(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        return []
    return [a for a in (_text(v, 200) for v in value if isinstance(v, str)) if "@" in a][:10]


def _mail_text(value, limit: int) -> str:
    """Multi-line text as KiGis suggests it, trimmed; line breaks are kept."""
    return value.strip()[:limit] if isinstance(value, str) else ""


def proposal_of(notice: Notice) -> Proposal | None:
    """The proposal that holds this draft (open, approved or executed), if any."""
    return (
        Proposal.objects.filter(skill=SKILL, run_urn=str(notice.urn), status__in=HOLDING)
        .order_by("-created_at")
        .first()
    )


def prepare_send(notice: Notice, *, by_user) -> Proposal:
    """Read the draft from KiGis and propose to finalise and send it (category C)."""
    beleg_id = _draft_id(notice)
    connection = _connection(
        (READ_TOOL, Tool.Classification.READ), (SEND_TOOL, Tool.Classification.WRITE)
    )
    with transaction.atomic():
        # Lock the notice so two quick clicks cannot create two proposals.
        Notice.objects.select_for_update().get(pk=notice.pk)
        if proposal_of(notice) is not None:
            raise OfferError("Für diesen Entwurf liegt schon ein Vorschlag.", reason="proposed")
        answer = _read(connection, READ_TOOL, beleg_id, by_user=by_user)
        beleg = answer.get("beleg") if isinstance(answer.get("beleg"), dict) else {}
        versand = beleg.get("versand") or answer.get("versand")
        versand = versand if isinstance(versand, dict) else {}
        if beleg.get("status") not in (None, "entwurf"):
            raise OfferError("Der Beleg ist in KiGis kein Entwurf mehr.", reason="resolved")
        recipients = _addresses(versand.get("empfaenger"))
        if not recipients:
            raise OfferError(
                "KiGis kennt für diesen Kunden keine Empfängeradresse. Bitte erst in KiGis "
                "die Rechnungs-E-Mail des Kunden erfassen.",
                reason="no_recipient",
            )
        bcc = _addresses(versand.get("bcc"))
        subject = _mail_text(versand.get("betreff"), 300)
        text = _mail_text(versand.get("text"), 5000)
        arguments = {"beleg_id": beleg_id, "bestaetigt": True}
        if subject:
            arguments["betreff"] = subject
        if text:
            arguments["text"] = text
        action = {
            "name": "send_invoice",
            "connection": CONNECTION,
            "tool": SEND_TOOL,
            "arguments": arguments,
            "target_args": ["beleg_id"],
            # What KiGis said when the proposal was made; KiGis decides the recipients itself.
            "shown": {"to": recipients, "bcc": bcc},
        }
        facts = Facts(
            skill=SKILL,
            status="ok",
            inputs={"beleg_id": beleg_id, "partner": notice.data.get("partner", "")},
            result=None,
            confidence=None,
        )
        decision = decide(facts, default_category=CATEGORY)
        partner = notice.data.get("partner") or "Kunde"
        return approvals.create(
            skill=SKILL,
            run_urn=str(notice.urn),
            category=CATEGORY,  # never lowered by a rule: sending cannot be undone
            title=f"Rechnung an {partner} festschreiben und senden",
            actions=[action],
            on_behalf_of=by_user,
            summary=(
                f"{notice.title} ({notice.detail}). KiGis vergibt beim Senden die Nummer, "
                f"erzeugt die endgültige PDF und schickt sie an {', '.join(recipients)}"
                + (f" (Blindkopie an {', '.join(bcc)})" if bcc else "")
                + ". Danach ist der Beleg nicht mehr änderbar."
            ),
            contexts=decision.contexts,
        )


def send_view(proposal: Proposal) -> dict | None:
    """What the proposal page shows for a send proposal: mail, recipients and the notice."""
    if proposal.skill != SKILL or not proposal.actions:
        return None
    action = proposal.actions[0]
    arguments = action.get("arguments") or {}
    shown = action.get("shown") or {}
    notice = None
    if proposal.run_urn.startswith("jeeves:notice:"):
        pk = proposal.run_urn.rsplit(":", 1)[-1]
        notice = Notice.objects.filter(pk=pk, source=SOURCE).first() if pk.isdigit() else None
    return {
        "to": shown.get("to") or [],
        "bcc": shown.get("bcc") or [],
        "subject": arguments.get("betreff", ""),
        "text": arguments.get("text", ""),
        "notice": notice,
    }


def _mail_changes(proposal: Proposal, subject: str, text: str) -> dict:
    arguments = (proposal.actions[0].get("arguments") or {}) if proposal.actions else {}
    subject, text = _mail_text(subject, 300), _mail_text(text, 5000)
    if not subject or not text:
        raise OfferError("Betreff und Anschreiben dürfen nicht leer sein.", reason="empty_mail")
    changes = {}
    if subject != arguments.get("betreff"):
        changes["betreff"] = subject
    if text != arguments.get("text"):
        changes["text"] = text
    return changes


def _send_proposal(proposal: Proposal) -> None:
    if proposal.skill != SKILL or not proposal.actions:
        raise OfferError("Kein Versand-Vorschlag für eine KiGis-Rechnung.", reason="not_send")


def edit_mail(proposal: Proposal, *, by_user, subject: str, text: str) -> Proposal:
    """The person rewrites subject and cover text of a pending send proposal. Only these two
    arguments change; the document id and ``bestaetigt`` stay as code set them."""
    _send_proposal(proposal)
    changes = _mail_changes(proposal, subject, text)
    if not changes:
        return proposal
    return approvals.correct(proposal, by_user=by_user, action_index=0, arguments=changes)


def approve_and_send(
    proposal: Proposal, *, by_user, expected_fingerprint: str, subject: str, text: str, note=""
) -> Proposal:
    """Approve with the mail as the person left it on the page: a changed subject or text is
    stored first, then the proposal is approved and sent. The fingerprint the page showed must
    still be the proposal's, so a page that is out of date never sends."""
    _send_proposal(proposal)
    if proposal.fingerprint != expected_fingerprint:
        raise approvals.ProposalError("Proposal changed.", reason="stale")
    changes = _mail_changes(proposal, subject, text)
    if changes:
        proposal = approvals.correct(proposal, by_user=by_user, action_index=0, arguments=changes)
    return approvals.approve(
        proposal, by_user=by_user, expected_fingerprint=proposal.fingerprint, note=note
    )
