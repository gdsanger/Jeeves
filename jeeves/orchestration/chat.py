"""The chat in the app, independent of any surface (ADR 0146).

A conversation is working memory: never indexed, no source of facts, deleted some days after its
last message. A message of the person becomes one task; each of its jobs does one thing, so
every job holds at most one model call: **decide** (``jeeves.agents.chat``) or run the read tool
that was decided (``jeeves.orchestration.chat_tools``). Steps and cost per message are capped by
code. The reply links only to things code returned while answering. Nothing is written.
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

from . import chat_tools, service
from .models import ChatConversation, ChatMessage, Task

NAME = "chat"
TEXT_MAX = 8_000
TITLE_MAX = 120
HISTORY_CHARS = 30_000
RESULT_CHARS = 8_000
REFS_SHOWN = 8


class ChatError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def enabled() -> bool:
    return bool(settings.JEEVES_CHAT_MODEL)


def conversations(user, limit: int = 20):
    return ChatConversation.objects.filter(on_behalf_of=user)[:limit]


def send(text: str, *, by_user, conversation: ChatConversation | None = None) -> ChatConversation:
    """Store the person's message and queue the reply. Without ``conversation`` a new one
    starts. One message is worked on at a time."""
    if not enabled():
        raise ChatError("Der Chat ist ausgeschaltet.", reason="disabled")
    text = (text or "").strip()
    if not text:
        raise ChatError("Bitte schreib eine Nachricht.", reason="empty")
    if len(text) > TEXT_MAX:
        raise ChatError("Die Nachricht ist zu lang.", reason="too_long")
    with transaction.atomic():
        if conversation is None:
            title = " ".join(text.split())[:TITLE_MAX]
            conversation = ChatConversation.objects.create(title=title, on_behalf_of=by_user)
        else:
            conversation = ChatConversation.objects.select_for_update().get(
                pk=conversation.pk, on_behalf_of=by_user
            )
            if conversation.busy:
                raise ChatError("Jeeves arbeitet noch an der letzten Antwort.", reason="busy")
        ChatMessage.objects.create(
            conversation=conversation, role=ChatMessage.Role.PERSON, text=text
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
        conversation.save(update_fields=["updated_at"])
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
        ).order_by("-pk")[: settings.JEEVES_CHAT_WINDOW]
    )
    window, used = [], 0
    for row in rows:
        used += len(row.text)
        if window and used > HISTORY_CHARS:
            break
        role = "christian" if row.role == ChatMessage.Role.PERSON else "jeeves"
        window.append({"role": role, "text": row.text[:HISTORY_CHARS]})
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
    if reply.pending:
        _run_tool(reply)
    elif not _decide(task, reply):
        return
    task.save(update_fields=["updated_at"])  # the sign of life recovery looks for
    service._enqueue(service.JOB_CHAT_STEP, task.pk)


def _run_tool(reply: ChatMessage) -> None:
    name, argument = reply.pending["tool"], reply.pending["argument"]
    outcome = chat_tools.run(name, argument, user=reply.conversation.on_behalf_of)
    result = json.dumps(outcome.result, ensure_ascii=False, default=str)
    if len(result) > RESULT_CHARS + 500:
        result = result[:RESULT_CHARS] + " […]"
    reply.steps = [
        *reply.steps,
        {"tool": name, "argument": argument, "result": result, "refs": outcome.refs},
    ]
    reply.pending = {}
    reply.save(update_fields=["steps", "pending", "updated_at"])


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
            tools={} if last else chat_tools.descriptions(),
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
