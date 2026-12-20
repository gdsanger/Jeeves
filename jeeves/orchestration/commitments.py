"""Promises ("Zusagen"), tracked by hand first (ADR 0119). The only place that writes them.

- **Model**: who owes what to whom (``direction`` mine/theirs and the counterparty), an
  optional due date, the original source by URN, the matter and status. Entered by the person
  (from the list or from a matter); a promise entered by hand is confirmed at once unless the
  person leaves it unconfirmed.
- **History**: every change (confirm, reschedule, complete, cancel, reopen, edit) is a
  ``CommitmentEvent`` with the person and the old and new values, and an audit entry.
- **Christian's next step** stays a ``Todo``: ``to_todo`` captures one on a click and links it.
- **Sent-mail follow-ups** (ADR 0079): a promise someone made in answer to Christian's mail can
  be linked to that ``SentMail``. While that follow-up still waits, the briefing leaves the
  promise out: Jeeves already reminds of the mail. A reply closes the follow-up, never the
  promise: only the person marks a promise fulfilled.
- **Briefing**: confirmed promises due today or overdue. Undated promises and unconfirmed ones
  are listed for review on the commitments page, not in the briefing.

No model is called here.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.connections.models import SentMail
from jeeves.context.models import Matter

from . import todos
from .models import Commitment, CommitmentEvent

WHAT_MAX = 300
WHO_MAX = 200


class CommitmentError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _event(commitment, action, *, by_user, before=None, note="") -> None:
    status_before, due_before = before or (commitment.status, commitment.due_on)
    CommitmentEvent.objects.create(
        commitment=commitment,
        action=action,
        from_status=status_before if before else "",
        to_status=commitment.status,
        from_due=due_before if before else None,
        to_due=commitment.due_on,
        note=note[:300],
        by_user=by_user,
    )
    audit.record(
        action=f"orchestration.commitment_{action}",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=commitment.urn,
        details={
            "direction": commitment.direction,
            "status": commitment.status,
            "due": commitment.due_on.isoformat() if commitment.due_on else None,
        },
    )


def _clean(value: str, limit: int, reason: str) -> str:
    value = " ".join(str(value or "").split())
    if not value:
        raise CommitmentError("Missing value.", reason=reason)
    return value[:limit]


def get(pk: int, user) -> Commitment | None:
    return Commitment.objects.filter(pk=pk, on_behalf_of=user).first()


def create(
    *,
    by_user,
    direction: str,
    what: str,
    counterparty: str,
    due_on: date | None = None,
    confirmed: bool = True,
    source_urn: str = "",
    matter: Matter | None = None,
    sent_mail: SentMail | None = None,
    note: str = "",
) -> Commitment:
    if direction not in Commitment.Direction.values:
        raise CommitmentError("Unknown direction.", reason="direction")
    if matter is not None and matter.on_behalf_of_id != by_user.pk:
        raise CommitmentError("Not your matter.", reason="matter")
    with transaction.atomic():
        commitment = Commitment.objects.create(
            direction=direction,
            what=_clean(what, WHAT_MAX, "what"),
            counterparty=_clean(counterparty, WHO_MAX, "counterparty"),
            due_on=due_on,
            status=Commitment.Status.CONFIRMED if confirmed else Commitment.Status.UNCONFIRMED,
            source_urn=str(source_urn or "")[:200],
            matter=matter,
            sent_mail=sent_mail,
            note=note or "",
            on_behalf_of=by_user,
        )
        _event(commitment, "created", by_user=by_user)
    return commitment


def _change(commitment: Commitment, action: str, *, by_user, allowed, note="", **fields):
    with transaction.atomic():
        current = Commitment.objects.select_for_update().get(pk=commitment.pk)
        if current.status not in allowed:
            raise CommitmentError("Not possible in this state.", reason="state")
        before = (current.status, current.due_on)
        for name, value in fields.items():
            setattr(current, name, value)
        if "status" in fields:
            current.closed_at = None if current.is_open else timezone.now()
        current.save()
        _event(current, action, by_user=by_user, before=before, note=note)
    return current


def confirm(commitment: Commitment, *, by_user) -> Commitment:
    return _change(
        commitment,
        "confirmed",
        by_user=by_user,
        allowed=(Commitment.Status.UNCONFIRMED,),
        status=Commitment.Status.CONFIRMED,
    )


def reschedule(commitment: Commitment, due_on: date | None, *, by_user, note="") -> Commitment:
    if due_on == commitment.due_on:
        return commitment
    return _change(
        commitment,
        "rescheduled",
        by_user=by_user,
        allowed=Commitment.OPEN,
        note=note,
        due_on=due_on,
    )


def complete(commitment: Commitment, *, by_user, note="") -> Commitment:
    """Only the person marks a promise fulfilled; nothing else calls this."""
    return _change(
        commitment,
        "done",
        by_user=by_user,
        allowed=Commitment.OPEN,
        note=note,
        status=Commitment.Status.DONE,
    )


def cancel(commitment: Commitment, *, by_user, note="") -> Commitment:
    return _change(
        commitment,
        "cancelled",
        by_user=by_user,
        allowed=Commitment.OPEN,
        note=note,
        status=Commitment.Status.CANCELLED,
    )


def reopen(commitment: Commitment, *, by_user, note="") -> Commitment:
    return _change(
        commitment,
        "reopened",
        by_user=by_user,
        allowed=(Commitment.Status.DONE, Commitment.Status.CANCELLED),
        note=note,
        status=Commitment.Status.CONFIRMED,
    )


def edit(commitment: Commitment, *, by_user, what: str, counterparty: str, note: str):
    return _change(
        commitment,
        "edited",
        by_user=by_user,
        allowed=Commitment.OPEN,
        what=_clean(what, WHAT_MAX, "what"),
        counterparty=_clean(counterparty, WHO_MAX, "counterparty"),
        note=note or "",
    )


def to_todo(commitment: Commitment, *, by_user):
    """Christian's next step for a promise, as a todo (once)."""
    if commitment.todo_id:
        return commitment.todo
    if commitment.direction == Commitment.Direction.MINE:
        text = f"Zusage an {commitment.counterparty}: {commitment.what}"
    else:
        text = f"Nachhaken bei {commitment.counterparty}: {commitment.what}"
    todo = todos.capture(text, by_user=by_user)
    if commitment.due_on:
        todo.due_on = commitment.due_on
        todo.save(update_fields=["due_on"])
    Commitment.objects.filter(pk=commitment.pk).update(todo=todo)
    commitment.todo = todo
    _event(commitment, "todo", by_user=by_user, note=str(todo.urn))
    return todo


# --- Reading ---------------------------------------------------------------------------------


def _open(user):
    return Commitment.objects.filter(on_behalf_of=user, status__in=Commitment.OPEN)


def lists(user) -> dict:
    """ "Von mir zugesagt", "Warte auf andere" (dated and confirmed) and the review list
    (undated or unconfirmed)."""
    rows = (
        _open(user)
        .select_related("matter", "sent_mail")
        .order_by(F("due_on").asc(nulls_last=True), "-created_at", "-pk")
    )
    review = Q(due_on__isnull=True) | Q(status=Commitment.Status.UNCONFIRMED)
    return {
        "mine": list(rows.filter(direction=Commitment.Direction.MINE).exclude(review)),
        "theirs": list(rows.filter(direction=Commitment.Direction.THEIRS).exclude(review)),
        "review": list(rows.filter(review)),
        "closed": list(
            Commitment.objects.filter(on_behalf_of=user)
            .exclude(status__in=Commitment.OPEN)
            .order_by("-closed_at", "-pk")[:10]
        ),
    }


def due(user, day: date) -> list[Commitment]:
    """Confirmed promises due on ``day`` or earlier. A promise whose sent mail is still
    followed up is left out: that reminder already exists."""
    return list(
        _open(user)
        .filter(status=Commitment.Status.CONFIRMED, due_on__isnull=False, due_on__lte=day)
        .exclude(sent_mail__status__in=SentMail.OPEN)
        .order_by("due_on", "pk")
    )


def upcoming(user, days: int = 7) -> list[Commitment]:
    """Confirmed open promises due within ``days`` (overdue included), soonest first, for the
    home page (ADR 0122). Undated or unconfirmed ones stay on the review list."""
    until = timezone.localdate() + timedelta(days=days)
    return list(
        _open(user)
        .filter(status=Commitment.Status.CONFIRMED, due_on__isnull=False, due_on__lte=until)
        .order_by("due_on", "pk")
    )


def briefing_rows(user, day: date) -> list[dict]:
    rows = []
    for commitment in due(user, day):
        overdue = commitment.due_on < day
        rows.append(
            {
                "title": commitment.what,
                "who": commitment.counterparty,
                "mine": commitment.direction == Commitment.Direction.MINE,
                "overdue": overdue,
                "due": commitment.due_on.isoformat(),
                "path": reverse("web:commitment", args=[commitment.pk]),
            }
        )
    return rows


def for_matter(matter: Matter) -> list[Commitment]:
    return list(matter.commitments.order_by(F("due_on").asc(nulls_last=True), "-pk"))
