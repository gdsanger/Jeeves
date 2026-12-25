"""The chat page (ADR 0146): shows a conversation and sends messages; all logic is the service."""

from __future__ import annotations

import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.orchestration import chat, chat_changes, chat_runs, outgoing_mail
from jeeves.orchestration.models import ChatChange, ChatConversation, Task

PROBLEMS = {
    "disabled": gettext_lazy("Der Chat ist ausgeschaltet."),
    "empty": gettext_lazy("Bitte schreib eine Nachricht."),
    "too_long": gettext_lazy("Die Nachricht ist zu lang."),
    "too_many_files": gettext_lazy("Höchstens zehn Dateien auf einmal."),
    "too_large": gettext_lazy("Eine Datei ist zu groß."),
    "empty_file": gettext_lazy("Eine Datei ist leer."),
    "removed": gettext_lazy(
        "Eine Datei hast du aus dem Kontext entfernt. Auf der Seite der Quelle kannst du sie "
        "wiederherstellen."
    ),
    "busy": gettext_lazy("Jeeves arbeitet noch an der letzten Antwort."),
    "not_waiting": gettext_lazy("Die Änderung ist nicht mehr offen."),
}
REPLY_PROBLEMS = {
    "budget_exceeded": gettext_lazy("Das KI-Budget ist aufgebraucht."),
    "cost_limit": gettext_lazy("Die Kostengrenze für diese Nachricht ist erreicht."),
    "timeout": gettext_lazy("Die Antwort hat zu lange gedauert."),
    "interrupted": gettext_lazy("Die Antwort wurde unterbrochen, z. B. durch einen Neustart."),
    "cancelled": gettext_lazy("Abgebrochen."),
    "no_price": gettext_lazy("Für das Chat-Modell fehlt ein Preis in der Preistabelle."),
    "not_configured": gettext_lazy("Der KI-Zugang ist nicht eingerichtet."),
}


def _tile(proposal: Proposal) -> dict:
    """A proposal as a tile: the same actions, fields and forms as on its own page."""
    actions = [
        {
            **action,
            "arguments_json": json.dumps(action.get("arguments", {}), ensure_ascii=False, indent=2),
            "shown_arguments": [
                (k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                for k, v in (action.get("arguments") or {}).items()
            ],
            "mail_body": approvals.mail_body_html(action),
            "can_attach": approvals.can_attach(action),
            "attachments": approvals.mail_attachments(action),
        }
        for action in proposal.actions
    ]
    return {
        "proposal": proposal,
        "actions": actions,
        "open": proposal.status in Proposal.OPEN,
        "failed": proposal.status == Proposal.Status.FAILED,
        "replaced": proposal.status == Proposal.Status.FOLDED,
        "mail": outgoing_mail.send_view(proposal),
        "has_mail_editor": any(a["mail_body"] for a in actions),
        "limits": approvals.limits_reached(proposal),
    }


def _change(change: ChatChange) -> dict:
    task, proposals = chat_runs.outcome_of(change)
    return {
        "change": change,
        "headline": chat_changes.headline(change),
        "details": chat_changes.details(change),
        "task": task,
        "proposals": [_tile(p) for p in proposals],
    }


def _thread(conversation) -> dict:
    rows = []
    working = running = False
    found = conversation.messages.prefetch_related("changes") if conversation else []
    for message in found:
        working = working or message.status == message.Status.WORKING
        problem = ""
        if message.error_type:
            problem = REPLY_PROBLEMS.get(
                message.error_type,
                _("Das hat nicht geklappt (%(code)s).") % {"code": message.error_type},
            )
        changes = [_change(c) for c in message.changes.all()]
        running = running or any(c["task"] and c["task"].status in Task.OPEN for c in changes)
        rows.append({"message": message, "problem": problem, "changes": changes})
    return {"conversation": conversation, "rows": rows, "working": working, "running": running}


def _own(request, pk: int) -> ChatConversation:
    return get_object_or_404(ChatConversation, pk=pk, on_behalf_of=request.user)


@login_required
@require_http_methods(["GET", "POST"])
def chat_page(request, pk: int | None = None):
    """A conversation, or the empty page that starts a new one with its first message."""
    conversation = _own(request, pk) if pk else None
    draft = ""
    if request.method == "POST":
        draft = request.POST.get("text", "")
        try:
            conversation = chat.send(
                draft,
                by_user=request.user,
                conversation=conversation,
                files=request.FILES.getlist("files"),
            )
        except chat.ChatError as exc:
            messages.error(request, PROBLEMS.get(exc.reason, str(exc)))
        else:
            return redirect("web:conversation", pk=conversation.pk)
    return render(
        request,
        "web/chat.html",
        {
            "nav": "chat",
            "enabled": chat.enabled(),
            "conversations": chat.conversations(request.user),
            "draft": draft,
            "retention_days": settings.JEEVES_CHAT_RETENTION_DAYS,
            **_thread(conversation),
        },
    )


@login_required
@require_GET
def chat_thread(request, pk: int):
    """The messages alone, polled while a reply is being written."""
    return render(request, "web/_chat_thread.html", _thread(_own(request, pk)))


@login_required
@require_POST
def chat_change(request, pk: int, action: str):
    """The person's click on a waiting change."""
    change = get_object_or_404(ChatChange, pk=pk, message__conversation__on_behalf_of=request.user)
    if action not in ("bestaetigen", "verwerfen"):
        raise Http404
    try:
        change = chat.decide_change(change, accept=action == "bestaetigen", by_user=request.user)
    except chat.ChatError as exc:
        messages.error(request, PROBLEMS.get(exc.reason, str(exc)))
    else:
        if change.status == ChatChange.Status.STALE:
            messages.error(
                request,
                _("Die Aufgabe hat sich inzwischen geändert. Es wurde nichts ausgeführt."),
            )
    return redirect("web:conversation", pk=change.message.conversation_id)


@login_required
@require_POST
def chat_delete(request):
    """Delete the ticked conversations; stay on the open one unless it was among them."""
    pks = [int(pk) for pk in request.POST.getlist("gespraech") if pk.isdecimal()]
    deleted, kept = chat.delete(pks, by_user=request.user)
    if deleted:
        messages.success(
            request,
            ngettext("%(n)d Gespräch gelöscht.", "%(n)d Gespräche gelöscht.", len(deleted))
            % {"n": len(deleted)},
        )
    if kept:
        messages.error(
            request,
            ngettext(
                "%(n)d Gespräch bleibt: Jeeves arbeitet dort noch.",
                "%(n)d Gespräche bleiben: Jeeves arbeitet dort noch.",
                kept,
            )
            % {"n": kept},
        )
    if not pks:
        messages.error(request, _("Wähl zuerst mindestens ein Gespräch aus."))
    current = request.POST.get("offen", "")
    if current.isdecimal() and int(current) not in deleted:
        return redirect("web:conversation", pk=int(current))
    return redirect("web:chat")
