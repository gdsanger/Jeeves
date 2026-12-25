"""The chat page (ADR 0146): shows a conversation and sends messages; all logic is the service."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_GET, require_http_methods

from jeeves.orchestration import chat
from jeeves.orchestration.models import ChatConversation

PROBLEMS = {
    "disabled": gettext_lazy("Der Chat ist ausgeschaltet."),
    "empty": gettext_lazy("Bitte schreib eine Nachricht."),
    "too_long": gettext_lazy("Die Nachricht ist zu lang."),
    "busy": gettext_lazy("Jeeves arbeitet noch an der letzten Antwort."),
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


def _thread(conversation) -> dict:
    rows = []
    working = False
    for message in conversation.messages.all() if conversation else []:
        working = working or message.status == message.Status.WORKING
        problem = ""
        if message.error_type:
            problem = REPLY_PROBLEMS.get(
                message.error_type,
                _("Das hat nicht geklappt (%(code)s).") % {"code": message.error_type},
            )
        rows.append({"message": message, "problem": problem})
    return {"conversation": conversation, "rows": rows, "working": working}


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
            conversation = chat.send(draft, by_user=request.user, conversation=conversation)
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
            **_thread(conversation),
        },
    )


@login_required
@require_GET
def chat_thread(request, pk: int):
    """The messages alone, polled while a reply is being written."""
    return render(request, "web/_chat_thread.html", _thread(_own(request, pk)))
