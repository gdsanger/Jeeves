"""Following up on mail that got no answer (ADR 0079).

Christian writes a mail, waits for an answer, and forgets to ask again. Jeeves reads the Sent
Items of every watched address, keeps the mails that wait for an answer and, when none has come
after a few days, drafts a short reminder in the same thread. Nothing is sent before Christian
approves that proposal in the app.

- **Recording** (``poll_sent``, schedule ``jeeves:sent-mail``): Sent Items are read by delta,
  with the same baseline as the inbox (only mail sent from now on). One job per mail
  (``record_sent``) reads its own new text (Graph ``uniqueBody``) and decides. Mail Jeeves sent
  (a chat mail, a reply) lands in Sent Items like any other and is treated the same way.
- **Does it wait for an answer?** Decided by code, never by a model (``expectation``): a
  question mark or a request ("Rückmeldung", "Bescheid", "let me know" …) in the mail's own
  text, exactly one To recipient (the reminder goes to that one address, Cc is left out), not to
  one of Christian's own addresses. Everything else is kept as "keine Antwort erwartet" and can
  be switched on by the person; the person can switch any of them off.
- **Answered**: a mail that arrives in the same thread (same connection, same Graph
  conversation) from someone else after it was sent closes it (``mail_arrived``), an automatic
  reply (out of office) does not. A later mail Christian sends in the same thread replaces the
  earlier one (``superseded``): the newest mail of a thread is the one that waits.
- **Due** on ``follow_up_on``: the day it was sent plus ``JEEVES_FOLLOW_UP_DAYS``, moved from a
  weekend to the Monday; the person can move it. From then on it stands under "Heute & morgen".
- **Draft** (``draft_due``, schedule ``jeeves:follow-ups``): once due, the skill
  ``JEEVES_FOLLOW_UP_SKILL`` writes the reminder; its one action, ``send_follow_up``, sends it
  after approval as a reply in the thread to the mail's one recipient. Mailbox and recipient come
  from the stored sent mail, never from a model. One draft per due date; a moved date allows a
  new one. If an answer arrives while the proposal waits, the proposal steps back (expired) and
  the tool refuses anyway.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django_q.tasks import async_task

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections import m365
from jeeves.connections.models import Connection, Mailbox, MailMessage, SentMail
from jeeves.core.principal import principal
from jeeves.skills.models import SkillRun

from . import service
from .models import Task

log = logging.getLogger(__name__)

JOB_RECORD_SENT = "jeeves.orchestration.jobs.record_sent"
EXCERPT_MAX = 4000
DRAFTS_PER_RUN = 10
RECENT_DAYS = 14

# A request for an answer in the mail's own text (lower case). A question mark counts too.
REQUESTS = (
    "rückmeldung",
    "bescheid",
    "melde dich",
    "meldet euch",
    "melden sie sich",
    "ihre antwort",
    "deine antwort",
    "eure antwort",
    "bitte um bestätigung",
    "bitte bestätig",
    "bitte um info",
    "bitte um kurze info",
    "bitte um antwort",
    "bitte um ihre einschätzung",
    "bitte um deine einschätzung",
    "let me know",
    "please confirm",
    "please advise",
    "get back to me",
    "your reply",
    "your feedback",
)
URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
# Subjects of automatic replies: they do not answer a mail.
AUTO_REPLY = re.compile(
    r"^\s*(automatische antwort|automatic reply|autoreply|auto-reply|abwesenheit|"
    r"abwesenheitsnotiz|out of office|nicht im büro|undeliverable|unzustellbar|"
    r"delivery status notification)",
    re.IGNORECASE,
)


# --- deciding -----------------------------------------------------------------------------


def _own_addresses() -> set[str]:
    return {a.lower() for a in Mailbox.objects.values_list("address", flat=True)}


def expectation(text: str, *, recipients: int, recipient: str, own: set[str]) -> str:
    """Why the mail waits for an answer, or why not, as a short code. ``question`` and
    ``request`` mean it waits; everything else that it does not."""
    if recipients == 0:
        return "no_recipient"
    if recipients > 1:
        return "several_recipients"
    if recipient.lower() in own:
        return "own_address"
    own_text = URL.sub(" ", text or "").lower()
    if not own_text.strip():
        return "empty"
    if "?" in own_text:
        return "question"
    if any(phrase in own_text for phrase in REQUESTS):
        return "request"
    return "no_question"


WAITING = ("question", "request")


def due_date(sent_at, days: int | None = None) -> date:
    """The day to follow up: sent day plus the setting, a weekend moved to the Monday."""
    days = settings.JEEVES_FOLLOW_UP_DAYS if days is None else days
    sent_day = timezone.localdate(sent_at) if sent_at else timezone.localdate()
    day = sent_day + timedelta(days=max(1, days))
    if day.weekday() >= 5:
        day += timedelta(days=7 - day.weekday())
    return day


# --- recording ----------------------------------------------------------------------------


def senders() -> list[Mailbox]:
    """One mailbox row per connection and address whose Sent Items are read: the first one,
    as for sending (a mailbox watched in several folders is one sender)."""
    seen: dict[tuple[int, str], Mailbox] = {}
    for mailbox in (
        Mailbox.objects.filter(
            enabled=True, connection__kind=Connection.Kind.M365, connection__enabled=True
        )
        .select_related("connection")
        .order_by("address", "pk")
    ):
        seen.setdefault((mailbox.connection_id, mailbox.address.lower()), mailbox)
    return [m for m in seen.values() if m.watch_sent]


def poll_sent(*, client_factory=None) -> int:
    """Record mail sent since the last poll from every watched address; returns how many."""
    user = principal()
    recorded = 0
    for mailbox in senders():
        try:
            client = client_factory(mailbox.connection) if client_factory else None
            headers = m365.sync_sent(mailbox, client=client)
        except Exception as exc:  # noqa: BLE001 - one broken mailbox must not stop the others
            error = type(exc).__name__
            if isinstance(exc, m365.GraphError):
                error = " · ".join(str(p) for p in (error, exc.status or "", exc.code) if p)
            log.warning("Mailbox %s: sent items sync failed (%s)", mailbox.pk, error)
            Mailbox.objects.filter(pk=mailbox.pk).update(sent_sync_error=error[:200])
            audit.record(
                action="connections.sent_sync_failed",
                on_behalf_of=user,
                outcome=AuditEntry.Outcome.FAILED,
                object_urn=mailbox.connection.urn,
                details={"mailbox_id": mailbox.pk, "error": error[:200]},
            )
            continue
        for header in headers:
            if header.removed:
                continue
            address, name = header.to[0] if len(header.to) == 1 else ("", "")
            try:
                with transaction.atomic():
                    sent = SentMail.objects.create(
                        mailbox=mailbox,
                        graph_id=header.graph_id,
                        internet_message_id=header.internet_message_id[:500],
                        conversation_id=header.conversation_id[:300],
                        subject=header.subject[:500],
                        recipient=address[:320],
                        recipient_name=name[:200],
                        to_count=min(len(header.to), 999),
                        sent_at=header.sent_at,
                    )
            except IntegrityError:
                continue  # seen before (delta replays a changed mail)
            recorded += 1
            transaction.on_commit(lambda pk=sent.pk: async_task(JOB_RECORD_SENT, pk))
    return recorded


def _same_thread(sent: SentMail) -> Q:
    return Q(
        mailbox__connection_id=sent.mailbox.connection_id, conversation_id=sent.conversation_id
    )


def _answer(sent: SentMail, own: set[str]) -> MailMessage | None:
    """A mail in the thread from someone else, after this one was sent."""
    if not sent.conversation_id or not sent.sent_at:
        return None
    for mail in MailMessage.objects.filter(_same_thread(sent), received_at__gt=sent.sent_at):
        if mail.sender.lower() not in own and not AUTO_REPLY.match(mail.subject or ""):
            return mail
    return None


def record_sent(sent_id: int, *, client=None) -> SentMail | None:
    """Read one sent mail's own text and decide whether it waits for an answer. Safe to run
    twice: only a new row is decided."""
    with transaction.atomic():
        sent = (
            SentMail.objects.select_for_update()
            .select_related("mailbox__connection")
            .filter(pk=sent_id, status=SentMail.Status.NEW)
            .first()
        )
        if sent is None:
            return None
    try:
        text = m365.fetch_own_text(sent.mailbox, sent.graph_id, client=client)
    except m365.GraphError as exc:
        SentMail.objects.filter(pk=sent.pk).update(
            status=SentMail.Status.FAILED, reason=f"graph_{exc.status or 'error'}"[:40]
        )
        return sent
    own = _own_addresses()
    reason = expectation(text, recipients=sent.to_count, recipient=sent.recipient, own=own)
    with transaction.atomic():
        sent = SentMail.objects.select_for_update().select_related("mailbox").get(pk=sent.pk)
        if sent.status != SentMail.Status.NEW:
            return sent
        sent.excerpt = text.strip()[:EXCERPT_MAX]
        sent.reason = reason
        earlier = []
        if sent.conversation_id and sent.sent_at:
            thread = SentMail.objects.filter(_same_thread(sent)).exclude(pk=sent.pk)
            if thread.filter(sent_at__gt=sent.sent_at).exists():
                # A later mail of the same thread was recorded first: that one waits.
                sent.status, sent.closed_at = SentMail.Status.SUPERSEDED, timezone.now()
                sent.save()
                return sent
            earlier = list(
                thread.select_for_update().filter(
                    status=SentMail.Status.WATCHING, sent_at__lt=sent.sent_at
                )
            )
        if reason in WAITING:
            sent.status = SentMail.Status.WATCHING
            sent.follow_up_on = due_date(sent.sent_at)
            # A reminder that waits again carries the count, so the next one knows.
            sent.reminders = max([sent.reminders, *[e.reminders for e in earlier]])
        else:
            sent.status = SentMail.Status.IGNORED
        sent.save()
        for older in earlier:
            _close(older, SentMail.Status.SUPERSEDED, answered_by=str(sent.urn))
        answer = _answer(sent, own) if sent.status == SentMail.Status.WATCHING else None
        if answer is not None:
            _close(sent, SentMail.Status.ANSWERED, answered_by=str(answer.urn))
    return sent


def _close(sent: SentMail, status: str, *, answered_by: str = "") -> None:
    sent.status, sent.closed_at = status, timezone.now()
    sent.answered_by = answered_by[:200]
    sent.save(update_fields=["status", "closed_at", "answered_by", "updated_at"])
    _step_back(sent, reason=status)


def mail_arrived(mail: MailMessage) -> int:
    """A mail arrived: it answers every waiting sent mail of its thread (ADR 0079). Called for
    each new mail when the inbox is polled. Returns how many it closed."""
    if not mail.conversation_id or AUTO_REPLY.match(mail.subject or ""):
        return 0
    if mail.sender.lower() in _own_addresses():
        return 0
    closed = 0
    with transaction.atomic():
        waiting = SentMail.objects.select_for_update().filter(
            mailbox__connection_id=mail.mailbox.connection_id,
            conversation_id=mail.conversation_id,
            status=SentMail.Status.WATCHING,
        )
        for sent in waiting:
            if mail.received_at and sent.sent_at and mail.received_at <= sent.sent_at:
                continue
            _close(sent, SentMail.Status.ANSWERED, answered_by=str(mail.urn))
            closed += 1
    return closed


# --- drafting -----------------------------------------------------------------------------


def _proposal(sent: SentMail) -> Proposal | None:
    """The proposal of the latest draft, if the draft task made one."""
    if not sent.draft_task_urn:
        return None
    urn = (
        SkillRun.objects.filter(task_urn=sent.draft_task_urn)
        .exclude(proposal_urn="")
        .order_by("-pk")
        .values_list("proposal_urn", flat=True)
        .first()
    )
    proposal_id = str(urn or "").rsplit(":", 1)[-1]
    return Proposal.objects.filter(pk=int(proposal_id)).first() if proposal_id.isdigit() else None


def _step_back(sent: SentMail, *, reason: str) -> None:
    """An open reminder proposal has nothing left to do: it expires, like one past its date."""
    proposal = _proposal(sent)
    if proposal is None or proposal.status not in Proposal.OPEN:
        return
    Proposal.objects.filter(pk=proposal.pk, status__in=Proposal.OPEN).update(
        status=Proposal.Status.EXPIRED
    )
    audit.record(
        action="approvals.expired",
        on_behalf_of=proposal.on_behalf_of,
        object_urn=proposal.urn,
        skill=proposal.skill,
        details={"reason": f"follow_up_{reason}"},
    )


def _draft(sent: SentMail, *, by_user, origin: str) -> Task | None:
    skill = settings.JEEVES_FOLLOW_UP_SKILL
    if not skill or not sent.recipient:
        return None
    inputs = {
        "sent_mail_urn": str(sent.urn),
        "mailbox_urn": str(sent.mailbox.urn),
        "to": sent.recipient,
        "days": max(0, (timezone.localdate() - timezone.localdate(sent.sent_at)).days)
        if sent.sent_at
        else 0,
        "earlier_reminders": sent.reminders,
    }
    if sent.recipient_name:
        inputs["to_name"] = sent.recipient_name[:200]
    task = service.submit(
        Task.Kind.SKILL,
        skill,
        inputs,
        on_behalf_of=by_user,
        origin=origin,
        origin_urn=str(sent.urn),
        contexts=list(sent.mailbox.contexts or []),
    )
    SentMail.objects.filter(pk=sent.pk).update(draft_task_urn=str(task.urn))
    sent.draft_task_urn = str(task.urn)
    return task


def draft_due(today: date | None = None) -> int:
    """Draft a reminder for every waiting mail that is due and has none for this due date."""
    today = today or timezone.localdate()
    user = principal()
    drafted = 0
    due = (
        SentMail.objects.filter(
            status=SentMail.Status.WATCHING, follow_up_on__lte=today, draft_task_urn=""
        )
        .exclude(recipient="")
        .select_related("mailbox")
        .order_by("follow_up_on", "pk")[:DRAFTS_PER_RUN]
    )
    for sent in due:
        with transaction.atomic():
            locked = SentMail.objects.select_for_update().filter(pk=sent.pk, draft_task_urn="")
            if not locked.exists():
                continue
            if _draft(sent, by_user=user, origin=Task.Origin.SCHEDULE) is not None:
                drafted += 1
    return drafted


# --- the person's choices -----------------------------------------------------------------


class FollowUpError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _audit(sent: SentMail, action: str, by_user, **details) -> None:
    audit.record(
        action=f"orchestration.follow_up_{action}",
        on_behalf_of=by_user,
        actor_user=by_user,
        object_urn=sent.urn,
        details=details,
    )


def watch(sent: SentMail, *, day: date | None = None, by_user) -> SentMail:
    """Wait for an answer after all (or on another day): set the due date; a new due date
    allows a new draft."""
    with transaction.atomic():
        sent = SentMail.objects.select_for_update().select_related("mailbox").get(pk=sent.pk)
        if sent.status not in (
            SentMail.Status.WATCHING,
            SentMail.Status.IGNORED,
            SentMail.Status.DISMISSED,
        ):
            raise FollowUpError("The mail no longer waits.", reason="closed")
        if not sent.recipient:
            raise FollowUpError("The mail has not exactly one recipient.", reason="recipient")
        day = day or due_date(sent.sent_at)
        if day < timezone.localdate():
            day = timezone.localdate()
        _step_back(sent, reason="moved")
        sent.status, sent.follow_up_on, sent.closed_at = SentMail.Status.WATCHING, day, None
        sent.by_person, sent.draft_task_urn = True, ""
        sent.save()
        _audit(sent, "watched", by_user, follow_up_on=day.isoformat())
    return sent


def dismiss(sent: SentMail, *, by_user) -> SentMail:
    """No reminder needed (answered by phone, no longer important …)."""
    with transaction.atomic():
        sent = SentMail.objects.select_for_update().get(pk=sent.pk)
        if sent.status != SentMail.Status.WATCHING:
            raise FollowUpError("The mail does not wait.", reason="closed")
        sent.by_person = True
        sent.save(update_fields=["by_person", "updated_at"])
        _close(sent, SentMail.Status.DISMISSED)
        _audit(sent, "dismissed", by_user)
    return sent


def draft_now(sent: SentMail, *, by_user) -> Task:
    """Draft the reminder now, before the due date or again after a rejected draft."""
    with transaction.atomic():
        sent = SentMail.objects.select_for_update().select_related("mailbox").get(pk=sent.pk)
        if sent.status != SentMail.Status.WATCHING:
            raise FollowUpError("The mail does not wait.", reason="closed")
        proposal = _proposal(sent)
        if proposal is not None and proposal.status in Proposal.OPEN:
            raise FollowUpError("A reminder waits for approval.", reason="open_proposal")
        task = _draft(sent, by_user=by_user, origin=Task.Origin.USER)
        if task is None:
            raise FollowUpError("No follow-up skill configured.", reason="no_skill")
        _audit(sent, "draft_requested", by_user, task=str(task.urn))
    return task


# --- reading ------------------------------------------------------------------------------


def get(pk: int) -> SentMail | None:
    return SentMail.objects.select_related("mailbox").filter(pk=pk).first()


def _row(sent: SentMail, today: date) -> dict:
    proposal = _proposal(sent)
    return {
        "sent": sent,
        "due": bool(sent.follow_up_on and sent.follow_up_on <= today),
        "overdue_since": sent.follow_up_on
        if sent.follow_up_on and sent.follow_up_on < today
        else None,
        "proposal": proposal,
        "proposal_open": proposal is not None and proposal.status in Proposal.OPEN,
        "drafting": bool(sent.draft_task_urn) and proposal is None,
    }


def waiting() -> list[dict]:
    today = timezone.localdate()
    return [
        _row(s, today)
        for s in SentMail.objects.filter(status=SentMail.Status.WATCHING)
        .select_related("mailbox")
        .order_by("follow_up_on", "sent_at", "pk")
    ]


def recent(days: int = RECENT_DAYS, limit: int = 40) -> list[SentMail]:
    """Recently sent mail that does not wait (any more): answered, ignored, closed."""
    since = timezone.now() - timedelta(days=days)
    return list(
        SentMail.objects.exclude(status__in=(SentMail.Status.WATCHING, SentMail.Status.NEW))
        .filter(sent_at__gte=since)
        .select_related("mailbox")
        .order_by("-sent_at", "-pk")[:limit]
    )


def agenda_rows(day: date, today: date) -> list[dict]:
    """Waiting mails due on ``day`` ("Heute & morgen"); overdue ones stand under today."""
    rows = []
    for sent in SentMail.objects.filter(
        status=SentMail.Status.WATCHING, follow_up_on__lte=day
    ).select_related("mailbox"):
        if sent.follow_up_on == day or (day == today and sent.follow_up_on < today):
            rows.append({"kind": "follow_up", **_row(sent, today)})
    rows.sort(key=lambda r: (r["sent"].follow_up_on, r["sent"].pk))
    return rows
