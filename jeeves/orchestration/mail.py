"""Central mail intake (ADR 0034).

Two jobs, each short enough for the cluster timeout:

- ``poll_mailboxes`` (schedule ``jeeves:mail``) reads the delta of every enabled mailbox and
  records new mail as ``MailMessage`` rows. The first sync of a mailbox is the baseline: old
  mail is never processed (ADR 0019).
- ``ingest_mail`` (one job per mail) fetches body and attachments in one GET, stores the
  attachments through ``jeeves.storage``, indexes the text under the mail's URN and accepts a
  ``mail.received`` event. Agents with that trigger (the mail butler) take it from there.

Microsoft 365 is only read. One mail is one event: the internet message id is the event's
external id, so the same mail in two watched mailboxes starts one task.
"""

from __future__ import annotations

import logging

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_q.tasks import async_task

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections import m365
from jeeves.connections.models import Mailbox, MailMessage
from jeeves.context import service as context
from jeeves.core.principal import principal
from jeeves.core.urn import URN
from jeeves.skills.models import SkillRun
from jeeves.storage.service import UploadRejected, store

from . import briefing, follow_ups, matters, service
from .models import Task

log = logging.getLogger(__name__)

JOB_INGEST_MAIL = "jeeves.orchestration.jobs.ingest_mail"
EVENT_TYPE = "mail.received"
EVENT_SOURCE = "m365"


def _queue_ingest(mail_id: int) -> None:
    # No model call: the short cluster timeout applies.
    transaction.on_commit(lambda: async_task(JOB_INGEST_MAIL, mail_id))


def _sync_error(exc: Exception) -> str:
    """A short, content-free reason: exception type, HTTP status and Graph or Entra code."""
    parts = [type(exc).__name__]
    if isinstance(exc, m365.GraphError):
        if exc.status:
            parts.append(str(exc.status))
        if exc.code:
            parts.append(exc.code)
    return " · ".join(parts)


def poll_mailboxes(*, client_factory=None) -> int:
    """Record new mail of every enabled mailbox; returns how many were recorded."""
    user = principal()
    recorded = 0
    for mailbox in Mailbox.objects.filter(enabled=True, connection__enabled=True).order_by("pk"):
        try:
            client = client_factory(mailbox.connection) if client_factory else None
            headers = m365.sync_mailbox(mailbox, on_behalf_of=user, client=client)
        except Exception as exc:  # noqa: BLE001 - one broken mailbox must not stop the others
            # DeltaExpired included: a person decides how to resume (reset the delta link).
            error = _sync_error(exc)
            log.warning("Mailbox %s: sync failed (%s)", mailbox.pk, error)
            mailbox.sync_error, mailbox.sync_error_at = error[:200], timezone.now()
            mailbox.save(update_fields=["sync_error", "sync_error_at"])
            audit.record(
                action="connections.mailbox_sync_failed",
                on_behalf_of=user,
                outcome=AuditEntry.Outcome.FAILED,
                object_urn=mailbox.connection.urn,
                details={"mailbox_id": mailbox.pk, "error": error[:200]},
            )
            continue
        for header in headers:
            if header.removed:
                continue
            if briefing.is_own_mail(header.sender, header.subject):
                continue  # Jeeves' own morning briefing to Christian (ADR 0080): not triaged
            try:
                with transaction.atomic():
                    mail = MailMessage.objects.create(
                        mailbox=mailbox,
                        graph_id=header.graph_id,
                        internet_message_id=header.internet_message_id[:500],
                        conversation_id=header.conversation_id[:300],
                        subject=header.subject[:500],
                        sender=header.sender[:320],
                        received_at=header.received_at,
                        has_attachments=header.has_attachments,
                    )
            except IntegrityError:
                continue  # seen before (delta replays a changed mail)
            recorded += 1
            _queue_ingest(mail.pk)
            # An answer in the thread of a mail Christian sent ends its follow-up (ADR 0079).
            follow_ups.mail_arrived(mail)
    return recorded


def _mail_text(mail: MailMessage, content: m365.MailContent, attachments: list[dict]) -> str:
    lines = [
        f"Von: {mail.sender}",
        f"An: {', '.join(content.to)}",
    ]
    if content.cc:
        lines.append(f"Cc: {', '.join(content.cc)}")
    if mail.received_at:
        lines.append(f"Datum: {timezone.localtime(mail.received_at):%d.%m.%Y %H:%M}")
    lines.append(f"Betreff: {mail.subject}")
    if attachments:
        lines.append("Anhänge: " + "; ".join(f"{a['name']} ({a['urn']})" for a in attachments))
    return "\n".join(lines) + "\n\n" + (content.text or "")


def ingest_mail(mail_id: int, *, client=None) -> MailMessage | None:
    """Fetch, store and index one mail, then accept its event. Safe to run twice."""
    with transaction.atomic():
        mail = (
            MailMessage.objects.select_for_update()
            .select_related("mailbox__connection")
            .filter(pk=mail_id)
            .first()
        )
        if mail is None or mail.status == MailMessage.Status.INGESTED:
            return mail
    user = principal()
    try:
        content = m365.fetch_message(mail.mailbox, mail.graph_id, client=client)
    except m365.GraphError as exc:
        mail.status, mail.error_type = MailMessage.Status.FAILED, f"graph_{exc.status or 'error'}"
        mail.save(update_fields=["status", "error_type", "updated_at"])
        return mail

    attachments = []
    for item in content.attachments:
        try:
            upload, created = store(ContentFile(item.data, name=item.name), uploaded_by=user)
        except UploadRejected:
            continue
        attachments.append({"urn": str(upload.urn), "name": item.name})
        if created:
            service.index_upload(upload)

    contexts = list(mail.mailbox.contexts or [])
    context.index_text(
        str(mail.urn),
        kind="mail",
        title=mail.subject or "(ohne Betreff)",
        text=_mail_text(mail, content, attachments),
        contexts=contexts,
        metadata={
            "sender": mail.sender,
            "mailbox": mail.mailbox.address,
            "received_at": mail.received_at.isoformat() if mail.received_at else "",
        },
        embed=False,  # the reindex job embeds; this job stays short
    )
    event, _new = service.accept_event(
        source=EVENT_SOURCE,
        external_id=mail.internet_message_id or f"{mail.mailbox_id}:{mail.graph_id}",
        type=EVENT_TYPE,
        on_behalf_of=user,
        occurred_at=mail.received_at,
        object_urn=str(mail.urn),
        payload={
            "mail_urn": str(mail.urn),
            "mailbox": mail.mailbox.address,
            "sender": mail.sender,
            "subject": mail.subject,
            "received_at": mail.received_at.isoformat() if mail.received_at else "",
            "attachments": attachments,
            "contexts": contexts,
        },
        contexts=contexts,
    )
    mail.attachments = attachments
    mail.event_urn = str(event.urn)
    mail.status, mail.error_type = MailMessage.Status.INGESTED, ""
    mail.save(update_fields=["attachments", "event_urn", "status", "error_type", "updated_at"])
    # Same thread as a matter's mail: attach; same sender: suggest (ADR 0065).
    matters.mail_arrived(mail)
    return mail


def overview(limit: int = 50) -> list[dict]:
    """Recent mail with what Jeeves made of it: task status, the butler's summary and the
    proposals its skills produced (for the app's mail page)."""
    mails = list(MailMessage.objects.select_related("mailbox")[:limit])
    tasks = {
        task.origin_urn: task
        for task in Task.objects.filter(
            origin_urn__in=[m.event_urn for m in mails if m.event_urn]
        ).order_by("created_at")
    }
    rows = []
    for mail in mails:
        task = tasks.get(mail.event_urn)
        agent_run = service.agent_run_of(task) if task else None
        proposal_ids = []
        if task is not None:
            for urn in (
                SkillRun.objects.filter(task_urn=str(task.urn))
                .exclude(proposal_urn="")
                .values_list("proposal_urn", flat=True)
            ):
                parsed = URN.parse(urn)
                if parsed.id.isdigit():
                    proposal_ids.append(int(parsed.id))
        rows.append(
            {
                "mail": mail,
                "task": task,
                "summary": agent_run.summary if agent_run else "",
                "proposals": list(Proposal.objects.filter(pk__in=proposal_ids)),
            }
        )
    return rows
