"""The chat in the app, independent of any surface (ADR 0146).

A conversation is working memory: never indexed, no source of facts, deleted some days after its
last message or earlier by the person (``delete``). A message of the person becomes one task; each
of its jobs does one thing, so every job holds at most one model call: **decide**
(``jeeves.agents.chat``) or run the read tool that was decided
(``jeeves.orchestration.chat_tools``). Steps and cost per message are capped by code. The reply
links only to things code returned while answering.

Changes to todos and matters (``jeeves.orchestration.chat_changes``) are stored as
``ChatChange`` and written in the same transaction as the step, so none happens twice. Once the
conversation holds text the person did not write (``foreign``, never cleared), a change of an
existing todo only waits; ``decide_change`` runs it on the person's click in the app. Skills,
new versions and mails come from ``jeeves.orchestration.chat_runs``; they end as proposals,
which only the person approves, in the web views and never here.

Files of a message go the usual upload way (``jeeves.orchestration.chat_files``). The reply waits,
without holding a worker, until they are read: ``pending`` is then ``{"reading": [urns]}``, and
the end of the index or vision job wakes it exactly once (``file_read``).
"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from jeeves.agents import chat as model_step
from jeeves.ai import gateway
from jeeves.ai.models import AiCall
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.core.urn import URN, InvalidURN

from . import chat_changes, chat_files, chat_runs, chat_tools, service
from .models import ChatChange, ChatConversation, ChatMessage, Task

NAME = "chat"
TEXT_MAX = 8_000
TITLE_MAX = 120
HISTORY_CHARS = 30_000
RESULT_CHARS = 8_000
REFS_SHOWN = 8
CHOICES_MAX = 6


class ChatError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def enabled() -> bool:
    return bool(settings.JEEVES_CHAT_MODEL)


def conversations(user, limit: int = 20):
    return ChatConversation.objects.filter(on_behalf_of=user)[:limit]


def send(
    text: str, *, by_user, conversation: ChatConversation | None = None, files=()
) -> ChatConversation:
    """Store the person's message with its files and queue the reply. Without ``conversation`` a
    new one starts. One message is worked on at a time."""
    if not enabled():
        raise ChatError("Der Chat ist ausgeschaltet.", reason="disabled")
    text, files = (text or "").strip(), list(files)
    if not text and not files:
        raise ChatError("Bitte schreib eine Nachricht.", reason="empty")
    if len(text) > TEXT_MAX:
        raise ChatError("Die Nachricht ist zu lang.", reason="too_long")
    if len(files) > chat_files.FILES_MAX:
        raise ChatError("Höchstens zehn Dateien auf einmal.", reason="too_many_files")
    with transaction.atomic():
        if conversation is None:
            title = " ".join((text or files[0].name or "Datei").split())[:TITLE_MAX]
            conversation = ChatConversation.objects.create(title=title, on_behalf_of=by_user)
        else:
            conversation = ChatConversation.objects.select_for_update().get(
                pk=conversation.pk, on_behalf_of=by_user
            )
            if conversation.busy:
                raise ChatError("Jeeves arbeitet noch an der letzten Antwort.", reason="busy")
        try:
            refs = chat_files.store(files, by_user=by_user, conversation=conversation)
        except chat_files.FileRefused as exc:
            raise ChatError("Eine Datei wurde nicht angenommen.", reason=exc.reason) from exc
        ChatMessage.objects.create(
            conversation=conversation, role=ChatMessage.Role.PERSON, text=text, refs=refs
        )
        reply = ChatMessage.objects.create(
            conversation=conversation,
            role=ChatMessage.Role.JEEVES,
            status=ChatMessage.Status.WORKING,
        )
        task = service.submit(
            Task.Kind.CHAT,
            NAME,
            {"message": reply.pk},
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(conversation.urn),
        )
        reply.task_urn = str(task.urn)
        reply.save(update_fields=["task_urn", "updated_at"])
        conversation.foreign = conversation.foreign or bool(refs)
        conversation.save(update_fields=["foreign", "updated_at"])
    return conversation


def _reply_of(task: Task) -> ChatMessage | None:
    return (
        ChatMessage.objects.select_related("conversation")
        .filter(pk=task.inputs.get("message"), status=ChatMessage.Status.WORKING)
        .first()
    )


def _history(reply: ChatMessage) -> list[dict]:
    """The window of the conversation before ``reply``: the newest messages, oldest first."""
    rows = list(
        ChatMessage.objects.filter(
            conversation=reply.conversation,
            status=ChatMessage.Status.DONE,
            pk__lt=reply.pk,
        )
        .prefetch_related("changes")
        .order_by("-pk")[: settings.JEEVES_CHAT_WINDOW]
    )
    window, used = [], 0
    for row in rows:
        used += len(row.text)
        if window and used > HISTORY_CHARS:
            break
        role = "christian" if row.role == ChatMessage.Role.PERSON else "jeeves"
        entry: dict = {"role": role, "text": row.text[:HISTORY_CHARS]}
        if row.refs and row.role == ChatMessage.Role.PERSON:
            entry["files"] = chat_files.told(row.refs)
        elif row.refs:
            entry["refs"] = [{"urn": r["urn"], "label": r["label"]} for r in row.refs]
        changes = [_told(c) for c in row.changes.all()]
        if changes:
            entry["changes"] = changes
        window.append(entry)
    return window[::-1]


def cost(reply: ChatMessage) -> Decimal:
    total = AiCall.objects.filter(run_urn=str(reply.urn)).aggregate(s=Sum("cost_eur"))["s"]
    return total or Decimal(0)


def _finish(task: Task, reply: ChatMessage, *, text: str = "", refs=(), error_type: str = ""):
    reply.text = text
    reply.refs = list(refs)
    reply.pending = {}
    reply.error_type = error_type
    reply.status = ChatMessage.Status.FAILED if error_type else ChatMessage.Status.DONE
    reply.save()
    reply.conversation.save(update_fields=["updated_at"])
    audit.record(
        action="orchestration.chat_reply",
        on_behalf_of=reply.conversation.on_behalf_of,
        outcome=AuditEntry.Outcome.FAILED if error_type else AuditEntry.Outcome.OK,
        object_urn=reply.urn,
        skill=model_step.SKILL,
        cost_eur=cost(reply),
        details={"steps": len(reply.steps), "error_type": error_type},
    )
    service.finish_task(
        task,
        status=Task.Status.FAILED if error_type else Task.Status.DONE,
        error_type=error_type,
    )


def fail(task: Task, error_type: str) -> None:
    """End a reply that cannot be finished (timeout, crash). Never restarted: it costs."""
    reply = _reply_of(task)
    if reply is None:
        service.finish_task(task, status=Task.Status.FAILED, error_type=error_type)
        return
    _finish(task, reply, error_type=error_type)


def cancelled(task: Task) -> None:
    """The task was cancelled: close its reply, so the conversation is free again."""
    ChatMessage.objects.filter(
        pk=task.inputs.get("message"), status=ChatMessage.Status.WORKING
    ).update(
        status=ChatMessage.Status.FAILED,
        error_type="cancelled",
        pending={},
        updated_at=timezone.now(),
    )


def run_step(task: Task) -> None:
    """One job of a reply: run the decided tool, or ask the model for the next step."""
    reply = _reply_of(task)
    if reply is None:
        if task.status == Task.Status.RUNNING:
            service.finish_task(task, status=Task.Status.FAILED, error_type="message_gone")
        return
    if "reading" in reply.pending or (
        not reply.pending and not reply.steps and _wait_for_files(reply)
    ):
        _wake(reply)
        return
    if "tool" in reply.pending:
        _run_tool(reply)
    elif not _decide(task, reply):
        return
    task.save(update_fields=["updated_at"])  # the sign of life recovery looks for
    service._enqueue(service.JOB_CHAT_STEP, task.pk)


def _wait_for_files(reply: ChatMessage) -> bool:
    """Let the reply wait if a file of its message is not read yet. The wait is stored before
    ``_wake`` looks again, so a file read in between is not missed."""
    urns = [urn for urn in chat_files.of_reply(reply) if not chat_files.ready(urn)]
    if not urns:
        return False
    return bool(
        ChatMessage.objects.filter(pk=reply.pk, status=ChatMessage.Status.WORKING).update(
            pending={"reading": urns}, updated_at=timezone.now()
        )
    )


def _wake(reply: ChatMessage, *, anyway: bool = False) -> bool:
    """Go on with a waiting reply once all its files are read; under the lock only one caller
    does. ``pending`` keeps a mark, so the reply never waits a second time."""
    with transaction.atomic():
        reply = ChatMessage.objects.select_for_update().get(pk=reply.pk)
        urns = reply.pending.get("reading")
        if reply.status != ChatMessage.Status.WORKING or urns is None:
            return False
        if not anyway and not all(chat_files.ready(urn) for urn in urns):
            return False
        reply.pending = {"files": "done"}
        reply.save(update_fields=["pending", "updated_at"])
        task = Task.objects.get(pk=URN.parse(reply.task_urn).id)
        task.save(update_fields=["updated_at"])
        service._enqueue(service.JOB_CHAT_STEP, task.pk)
    return True


def file_read(urn: str) -> None:
    """An index or vision job is done with this upload: wake the replies that wait for it."""
    for reply in ChatMessage.objects.filter(
        status=ChatMessage.Status.WORKING, pending__contains={"reading": [str(urn)]}
    ):
        _wake(reply)


def stop_waiting(task: Task) -> bool:
    """Recovery: a file was never read (lost job). Answer without its text instead of failing."""
    reply = _reply_of(task)
    return reply is not None and _wake(reply, anyway=True)


def _told(change: ChatChange) -> dict:
    """A change as the model sees it in the history: ids and states, no text."""
    told = {"tool": change.tool, "urn": change.target_urn, "status": change.status}
    task, proposals = chat_runs.outcome_of(change)
    if task is not None:
        told["task_status"] = task.status
    if proposals:
        told["proposals"] = [{"urn": str(p.urn), "status": p.status} for p in proposals]
    return told


def _known(conversation: ChatConversation) -> chat_changes.Ledger:
    """Everything a target may come from: what tools returned and what the person typed here."""
    known = chat_changes.Ledger()
    for message in conversation.messages.all():
        if message.role == ChatMessage.Role.PERSON:
            if message.text:
                known.typed.append(message.text)
            known.urns.update(ref["urn"] for ref in message.refs)
        for step in message.steps:
            known.urns.update(step.get("refs") or {})
            known.read_addresses |= chat_changes.addresses_in(step.get("result", ""))
    for change in ChatChange.objects.filter(message__conversation=conversation):
        known.proposals.update(str(p.urn) for p in chat_runs.outcome_of(change)[1])
    return known


def _change(reply: ChatMessage, name: str, argument: str) -> chat_tools.Outcome:
    """Make the change, or let it wait for a click when foreign text is around."""
    conversation = reply.conversation
    user = conversation.on_behalf_of
    try:
        prepared = chat_changes.prepare(name, argument, user=user, known=_known(conversation))
        waits = conversation.foreign and chat_changes.CHANGES[name].waits(prepared)
        if not waits:
            with transaction.atomic():
                prepared = chat_changes.apply(
                    name, prepared, user=user, own_words=not conversation.foreign
                )
    except chat_changes.ChangeError as exc:
        return chat_tools.Outcome({"error": str(exc)}, choices=exc.choices)
    if waits and _waiting(conversation).filter(target_urn=prepared.target_urn, tool=name).exists():
        return chat_tools.Outcome({"error": "Such a change of this todo already waits."})
    change = ChatChange.objects.create(
        message=reply,
        tool=name,
        arguments=prepared.arguments,
        before=prepared.before,
        target_urn=prepared.target_urn,
        label=prepared.label[:200],
        path=prepared.path,
        status=ChatChange.Status.WAITING if waits else ChatChange.Status.DONE,
        decided_at=None if waits else timezone.now(),
    )
    _audit_change(change)
    status = "waiting_for_click" if waits else "done"
    if name in chat_runs.RUNS and not waits:
        # The answers offered on the way are settled by a proposal.
        reply.choices = []
        status = "waiting_for_approval" if name == "propose_mail" else "started"
    outcome = chat_tools.Outcome({"urn": prepared.target_urn, "status": status})
    if name.startswith("create_"):
        outcome.ref(prepared.target_urn, prepared.label, prepared.path)
    return outcome


def _waiting(conversation: ChatConversation):
    return ChatChange.objects.filter(
        message__conversation=conversation, status=ChatChange.Status.WAITING
    )


def _audit_change(change: ChatChange, *, by_user=None) -> None:
    audit.record(
        action="orchestration.chat_change",
        on_behalf_of=change.message.conversation.on_behalf_of,
        actor_user=by_user,
        object_urn=change.target_urn,
        skill=model_step.SKILL,
        details={
            "tool": change.tool,
            "status": change.status,
            "message": str(change.message.urn),
        },
    )


def decide_change(change: ChatChange, *, accept: bool, by_user) -> ChatChange:
    """The person's click on a waiting change: run it once, or drop it. If the todo changed in
    the meantime the change is stale and does nothing."""
    with transaction.atomic():
        change = (
            ChatChange.objects.select_for_update(of=("self",))
            .select_related("message__conversation")
            .get(pk=change.pk, message__conversation__on_behalf_of=by_user)
        )
        if change.status != ChatChange.Status.WAITING:
            raise ChatError("Die Änderung ist nicht mehr offen.", reason="not_waiting")
        if not accept:
            change.status = ChatChange.Status.DISMISSED
        elif not chat_changes.is_current(change):
            change.status = ChatChange.Status.STALE
        else:
            prepared = chat_changes.Prepared(
                arguments=change.arguments,
                target_urn=change.target_urn,
                label=change.label,
                path=change.path,
                before=change.before,
            )
            try:
                with transaction.atomic():
                    chat_changes.apply(change.tool, prepared, user=by_user, own_words=False)
            except chat_changes.ChangeError:
                change.status = ChatChange.Status.STALE
            else:
                change.target_urn = prepared.target_urn
                change.status = ChatChange.Status.DONE
        change.decided_at = timezone.now()
        change.save(update_fields=["status", "target_urn", "decided_at"])
        _audit_change(change, by_user=by_user)
    return change


def _run_tool(reply: ChatMessage) -> None:
    """Run the decided tool. A read tool may ask the embedding host, so it runs before the
    locks; a change runs inside them."""
    name, argument = reply.pending["tool"], reply.pending["argument"]
    outcome = None
    if name not in chat_changes.CHANGES:
        outcome = chat_tools.run(name, argument, user=reply.conversation.on_behalf_of)
    _save_step(reply, name, argument, outcome)


@transaction.atomic
def _save_step(reply: ChatMessage, name: str, argument: str, outcome) -> None:
    """The step, its change and the mark are saved together or not at all; the lock keeps a
    cancelled or repeated job from writing."""
    conversation = ChatConversation.objects.select_for_update().get(pk=reply.conversation_id)
    reply = ChatMessage.objects.select_for_update().get(pk=reply.pk)
    if reply.status != ChatMessage.Status.WORKING or "tool" not in reply.pending:
        return
    reply.conversation = conversation
    if outcome is None:
        outcome = _change(reply, name, argument)
    if outcome.foreign and not conversation.foreign:
        conversation.foreign = True
        conversation.save(update_fields=["foreign", "updated_at"])
    result = json.dumps(outcome.result, ensure_ascii=False, default=str)
    if len(result) > RESULT_CHARS + 500:
        result = result[:RESULT_CHARS] + " […]"
    reply.steps = [
        *reply.steps,
        {"tool": name, "argument": argument, "result": result, "refs": outcome.refs},
    ]
    reply.pending = {}
    reply.choices = list(dict.fromkeys([*reply.choices, *outcome.choices]))[:CHOICES_MAX]
    reply.save(update_fields=["steps", "pending", "choices", "updated_at"])


def _decide(task: Task, reply: ChatMessage) -> bool:
    """One model call. ``True`` if a tool was chosen and the next job has work to do."""
    if cost(reply) >= Decimal(str(settings.JEEVES_CHAT_COST_LIMIT_EUR)):
        _finish(task, reply, error_type="cost_limit")
        return False
    last = len(reply.steps) >= settings.JEEVES_CHAT_MAX_STEPS
    try:
        decision = model_step.decide(
            _history(reply),
            [{k: step[k] for k in ("tool", "argument", "result")} for step in reply.steps],
            tools={} if last else {**chat_tools.descriptions(), **chat_changes.descriptions()},
            run_urn=reply.urn,
        )
    except gateway.GatewayError as exc:
        _finish(task, reply, error_type=exc.error_type or "error")
        return False
    if decision is None:
        _finish(task, reply, error_type="decision_unreadable")
        return False
    if decision.action == model_step.ANSWER:
        _finish(task, reply, text=decision.text, refs=_links(reply, decision.refs))
        return False
    reply.pending = {"tool": decision.action, "argument": decision.argument}
    reply.save(update_fields=["pending", "updated_at"])
    return True


def _links(reply: ChatMessage, urns) -> list[dict]:
    """The links under a reply: only URNs that a tool returned while answering it."""
    known: dict[str, dict] = {}
    for step in reply.steps:
        known.update(step.get("refs") or {})
    return [{"urn": urn, **known[urn]} for urn in dict.fromkeys(urns) if urn in known][:REFS_SHOWN]


def conversation_of(urn: str) -> ChatConversation | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if parsed.type != "conversation" or not parsed.id.isdigit():
        return None
    return ChatConversation.objects.filter(pk=int(parsed.id)).first()


def delete(pks, *, by_user) -> tuple[list[int], int]:
    """The person deletes conversations, waiting changes included. Tasks, proposals, files and
    audit entries stay. One that Jeeves still works in is kept: a reply being written, or a new
    version of a proposal whose run still has to replace the old one. Returns the deleted ids
    and how many were kept."""
    deleted, kept = [], 0
    with transaction.atomic():
        rows = ChatConversation.objects.select_for_update().filter(pk__in=pks, on_behalf_of=by_user)
        for conversation in rows.order_by("pk"):
            if conversation.busy or _revising(conversation):
                kept += 1
                continue
            audit.record(
                action="orchestration.chat_deleted",
                on_behalf_of=by_user,
                actor_user=by_user,
                object_urn=conversation.urn,
                details={"messages": conversation.messages.count()},
            )
            deleted.append(conversation.pk)
            conversation.delete()
    return deleted, kept


def _revising(conversation: ChatConversation) -> bool:
    changes = ChatChange.objects.filter(message__conversation=conversation, tool="revise_proposal")
    tasks = (chat_runs.outcome_of(change)[0] for change in changes)
    return any(task is not None and task.status in Task.OPEN for task in tasks)


def purge(now=None) -> int:
    """Delete conversations whose last message is older than the retention (ADR 0146).
    Tasks and audit entries stay; they hold no message text."""
    now = now or timezone.now()
    old = ChatConversation.objects.filter(
        updated_at__lt=now - timedelta(days=settings.JEEVES_CHAT_RETENTION_DAYS)
    )
    count = old.count()
    if count:
        old.delete()
    return count
