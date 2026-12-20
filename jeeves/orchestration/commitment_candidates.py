"""Candidate promises from mail (ADR 0120). The only place that writes them.

- **Extraction** starts only by a person's click on a mail (received or sent): one task of the
  skill ``JEEVES_COMMITMENT_SKILL`` (writes nothing) per mail. Sent mail carries only its own
  new text (``SentMail.excerpt``, Graph ``uniqueBody``); quoted history is not there.
- **Applying** the result is code: each promise is checked (direction, quote found in the
  mail, responsible party), the date resolved against the mail's date in Europe/Berlin
  (``commitment_dates``), and stored as a ``CommitmentCandidate``. Ambiguous dates, unclear or
  third parties, uncertain promises, quotes not found in the mail and a missing counterparty
  are flagged for review. The same promise is suggested once per thread: a quoted reply or a
  second run of the same mail finds the existing key and adds nothing.
- **Outcomes** only by the person: confirm (unchanged), confirm edited, link to an existing
  commitment, dismiss. Only confirm and edit create a ``Commitment`` (``commitments.create``,
  confirmed). Every outcome is audited; ``pilot`` counts them with the J07 definition
  (unchanged ÷ unchanged + edited + dismissed) and ``pilot_report`` compares stored candidates
  with a hand-labelled set (missed and incorrect suggestions).

Nothing here reminds, sends or confirms by itself; unreviewed candidates are read only by the
commitments page.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.connections.models import MailMessage, SentMail
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN

from . import commitment_dates, commitments, service
from .models import Commitment, CommitmentCandidate, Task

SKILL_SETTING = "JEEVES_COMMITMENT_SKILL"
DEFAULT_SKILL = "extract-commitments"
HUMAN = (
    CommitmentCandidate.Status.CONFIRMED,
    CommitmentCandidate.Status.EDITED,
    CommitmentCandidate.Status.DISMISSED,
)


class CandidateError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def skill_name() -> str:
    return getattr(settings, SKILL_SETTING, DEFAULT_SKILL)


def _normal(text: str) -> str:
    text = re.sub(r"^[>\s]+", "", str(text or ""), flags=re.MULTILINE)
    return " ".join(re.sub(r"[\"'„“”‚‘’»«]", "", text).lower().split())


def _message(source_urn: str):
    """(kind, object) for a mail or sent mail URN of this instance, else ``None``."""
    try:
        urn = URN.parse(source_urn)
    except InvalidURN:
        return None
    if urn.system != "jeeves" or not urn.id.isdigit():
        return None
    if urn.type == "mail":
        mail = MailMessage.objects.filter(pk=int(urn.id)).first()
        return ("mail", mail) if mail else None
    if urn.type == "sent_mail":
        sent = SentMail.objects.filter(pk=int(urn.id)).first()
        return ("sent_mail", sent) if sent else None
    return None


def _message_at(kind: str, message):
    return message.received_at if kind == "mail" else message.sent_at


def _text(kind: str, message) -> str:
    if kind == "sent_mail":
        return message.excerpt or ""
    return context.text_for(str(message.urn)) or ""


def extract(source_urn: str, *, by_user) -> Task:
    """Start the extraction for one mail, on the person's click."""
    found = _message(source_urn)
    if found is None:
        raise CandidateError("Unknown mail.", reason="unknown_source")
    kind, message = found
    if kind == "sent_mail" and not message.excerpt:
        raise CandidateError("The sent mail has no text.", reason="no_text")
    message_at = _message_at(kind, message)
    inputs = {"mail_urn" if kind == "mail" else "sent_mail_urn": str(message.urn)}
    if message_at:
        inputs["message_date"] = timezone.localtime(message_at).strftime("%d.%m.%Y %H:%M")
    return service.submit(
        Task.Kind.SKILL,
        skill_name(),
        inputs,
        on_behalf_of=by_user,
        origin=Task.Origin.USER,
        origin_urn=str(message.urn),
        followup=Task.Followup.EXTRACT_COMMITMENTS,
    )


def _reasons(item: dict, quote_found: bool, date_state: str) -> list[str]:
    reasons = []
    if date_state == commitment_dates.AMBIGUOUS:
        reasons.append("date")
    if item["responsible"] in ("unclear", "third_party"):
        reasons.append("party")
    if (item["direction"] == "mine") != (item["responsible"] == "christian") and item[
        "responsible"
    ] not in ("unclear", "third_party"):
        reasons.append("direction")
    if item.get("uncertain"):
        reasons.append("uncertain")
    if not quote_found:
        reasons.append("quote")
    if not str(item.get("counterparty") or "").strip():
        reasons.append("counterparty")
    return reasons


def _valid(item) -> bool:
    return (
        isinstance(item, dict)
        and item.get("direction") in Commitment.Direction.values
        and item.get("responsible") in ("christian", "counterparty", "third_party", "unclear")
        and str(item.get("what") or "").strip()
        and str(item.get("quote") or "").strip()
    )


def apply_extraction(task: Task, run) -> int:
    """Store the candidates of a finished run. Returns how many are new."""
    if run is None or run.status != "ok" or not isinstance(run.result, dict):
        return 0
    found = _message(task.origin_urn)
    if found is None:
        return 0
    kind, message = found
    message_at = _message_at(kind, message)
    # Received and sent mail of one Graph conversation share the thread.
    thread = f"conv:{message.conversation_id}" if message.conversation_id else task.origin_urn
    text = _normal(_text(kind, message))
    created = 0
    for item in run.result.get("commitments") or []:
        if not _valid(item):
            continue
        quote = str(item["quote"])[:500]
        due_on, state = commitment_dates.resolve(item.get("date_expression"), message_at)
        quote_found = bool(_normal(quote)) and _normal(quote) in text
        key = hashlib.sha256(f"{thread}|{item['direction']}|{_normal(quote)}".encode()).hexdigest()
        try:
            with transaction.atomic():
                candidate = CommitmentCandidate.objects.create(
                    source_urn=task.origin_urn,
                    thread=thread[:300],
                    message_at=message_at,
                    run_urn=str(run.urn),
                    direction=item["direction"],
                    responsible=item["responsible"],
                    counterparty=str(item.get("counterparty") or "")[:200],
                    what=str(item["what"])[:300],
                    quote=quote,
                    quote_found=quote_found,
                    date_expression=str(item.get("date_expression") or "")[:100],
                    due_on=due_on,
                    date_state=state,
                    uncertainty=str(item.get("uncertainty") or "")[:300],
                    review_reasons=_reasons(item, quote_found, state),
                    key=key,
                    on_behalf_of=task.on_behalf_of,
                )
        except IntegrityError:
            continue  # already suggested for this thread (quoted reply, second run)
        created += 1
        audit.record(
            action="orchestration.commitment_candidate_suggested",
            on_behalf_of=task.on_behalf_of,
            object_urn=URN("jeeves", "commitmentcandidate", str(candidate.pk)),
            skill=run.skill,
            details={"review": candidate.review_reasons, "date": state},
        )
    return created


# --- The person's outcomes -------------------------------------------------------------------


def _decide(candidate: CommitmentCandidate, status: str, *, by_user, commitment=None):
    with transaction.atomic():
        current = CommitmentCandidate.objects.select_for_update().get(pk=candidate.pk)
        if current.status != CommitmentCandidate.Status.SUGGESTED:
            raise CandidateError("Already decided.", reason="decided")
        if current.on_behalf_of_id != by_user.pk:
            raise CandidateError("Not yours.", reason="foreign")
        current.status = status
        current.commitment = commitment
        current.decided_at = timezone.now()
        current.save(update_fields=["status", "commitment", "decided_at"])
    audit.record(
        action=f"orchestration.commitment_candidate_{status}",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=URN("jeeves", "commitmentcandidate", str(current.pk)),
        details={"commitment": str(commitment.urn) if commitment else ""},
    )
    return current


def confirm(
    candidate: CommitmentCandidate,
    *,
    by_user,
    what: str | None = None,
    counterparty: str | None = None,
    direction: str | None = None,
    due_on: date | None = None,
    due_given: bool = False,
) -> Commitment:
    """The person takes the suggestion, unchanged or edited, as a confirmed commitment."""
    if candidate.status != CommitmentCandidate.Status.SUGGESTED:
        raise CandidateError("Already decided.", reason="decided")
    values = {
        "what": candidate.what if what is None else what,
        "counterparty": candidate.counterparty if counterparty is None else counterparty,
        "direction": candidate.direction if direction is None else direction,
        "due_on": due_on if due_given else candidate.due_on,
    }
    original = {
        "what": candidate.what,
        "counterparty": candidate.counterparty,
        "direction": candidate.direction,
        "due_on": candidate.due_on,
    }
    edited = {k: v for k, v in values.items() if str(v or "").strip() != str(original[k] or "")}
    try:
        commitment = commitments.create(
            by_user=by_user,
            source_urn=candidate.source_urn,
            confirmed=True,
            **values,
        )
    except commitments.CommitmentError as exc:
        raise CandidateError("Incomplete.", reason=exc.reason) from exc
    status = CommitmentCandidate.Status.EDITED if edited else CommitmentCandidate.Status.CONFIRMED
    _decide(candidate, status, by_user=by_user, commitment=commitment)
    return commitment


def link(candidate: CommitmentCandidate, commitment: Commitment, *, by_user):
    if commitment.on_behalf_of_id != by_user.pk:
        raise CandidateError("Not yours.", reason="foreign")
    return _decide(
        candidate, CommitmentCandidate.Status.LINKED, by_user=by_user, commitment=commitment
    )


def dismiss(candidate: CommitmentCandidate, *, by_user):
    return _decide(candidate, CommitmentCandidate.Status.DISMISSED, by_user=by_user)


# --- Reading ---------------------------------------------------------------------------------


def open_candidates(user):
    return list(
        CommitmentCandidate.objects.filter(
            on_behalf_of=user, status=CommitmentCandidate.Status.SUGGESTED
        ).order_by("-created_at", "-pk")
    )


def for_source(user, source_urn: str):
    return list(
        CommitmentCandidate.objects.filter(on_behalf_of=user, source_urn=source_urn).order_by("pk")
    )


def pilot(user) -> dict:
    """Outcomes of the suggestions so far, with the J07 definition of acceptance."""
    counts = {status: 0 for status in CommitmentCandidate.Status.values}
    for status in CommitmentCandidate.objects.filter(on_behalf_of=user).values_list(
        "status", flat=True
    ):
        counts[status] += 1
    judged = sum(counts[s] for s in HUMAN)
    return {
        **counts,
        "judged": judged,
        "acceptance": round(100 * counts["confirmed"] / judged) if judged else None,
    }


def pilot_report(labels: list[dict], user) -> dict:
    """Compare stored candidates with a hand-labelled set.

    ``labels``: ``[{"source_urn": …, "expected": [{"direction": …, "quote": …}, …]}, …]``; an
    empty ``expected`` means the mail holds no promise. A candidate matches a label of the same
    source and direction when one quote contains the other (normalised). Unmatched labels are
    *missed*, unmatched candidates *incorrect*."""
    missed, incorrect, matched = [], [], 0
    for entry in labels:
        source = entry["source_urn"]
        found = [c for c in for_source(user, source)]
        expected = list(entry.get("expected") or [])
        used = set()
        for label in expected:
            want = _normal(label["quote"])
            hit = next(
                (
                    c
                    for c in found
                    if c.pk not in used
                    and c.direction == label["direction"]
                    and (want in _normal(c.quote) or _normal(c.quote) in want)
                ),
                None,
            )
            if hit is None:
                missed.append({"source_urn": source, **label})
            else:
                used.add(hit.pk)
                matched += 1
        incorrect += [
            {"source_urn": source, "direction": c.direction, "quote": c.quote}
            for c in found
            if c.pk not in used
        ]
    return {"matched": matched, "missed": missed, "incorrect": incorrect}
