"""Mail pages: mailbox overview, new mail (ADR 0074, ADR 0075) and follow-ups (ADR 0079).

No business logic here: everything goes through ``jeeves.orchestration``.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.approvals import service as approvals
from jeeves.connections.models import Mailbox
from jeeves.orchestration import follow_ups, outgoing_mail, web_research
from jeeves.orchestration import mail as mail_intake
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import WebResearch

from ..forms import NewMailForm
from .common import _report


@login_required
def mail_page(request):
    return render(
        request,
        "web/mail.html",
        {
            "nav": "mail",
            "mailboxes": Mailbox.objects.select_related("connection"),
            "rows": mail_intake.overview(),
        },
    )


FOLLOW_UP_PROBLEMS = {
    "closed": gettext_lazy("Die Mail wartet nicht mehr auf eine Antwort."),
    "recipient": gettext_lazy(
        "Die Mail ging nicht an genau einen Empfänger: dafür schlage ich keine Erinnerung vor."
    ),
    "open_proposal": gettext_lazy("Eine Erinnerung wartet schon auf deine Freigabe."),
    "no_skill": gettext_lazy("Kein Skill für Erinnerungen eingerichtet."),
}


NEW_MAIL_PROBLEMS = {
    "unknown_sender": gettext_lazy("Dieses Postfach gibt es nicht (mehr). Bitte neu wählen."),
    "no_sender": gettext_lazy("Bitte ein Postfach wählen."),
    "recipient": gettext_lazy("Bitte genau eine gültige E-Mail-Adresse angeben."),
    "subject": gettext_lazy("Eine neue Mail braucht einen Betreff."),
    "empty": gettext_lazy("Der Text ist leer."),
    "too_long": gettext_lazy("Der Text ist zu lang."),
    "unknown_tool": gettext_lazy(
        "Für dieses Postfach ist das Senden noch nicht eingerichtet: unter Verbindungen die "
        "Werkzeuge abrufen und „send_mail“ als schreibend einstufen."
    ),
}


@login_required
def follow_ups_page(request):
    """Sent mail waiting for an answer (ADR 0079), plus what recently stopped waiting."""
    return render(
        request,
        "web/follow_ups.html",
        {
            "nav": "mail",
            "rows": follow_ups.waiting(),
            "recent": follow_ups.recent(),
            "days": settings.JEEVES_FOLLOW_UP_DAYS,
            "today": timezone.localdate(),
            "senders": follow_ups.senders(),
        },
    )


@login_required
@require_POST
def follow_up_action(request, pk: int, action: str):
    sent = follow_ups.get(pk)
    if sent is None:
        raise Http404
    try:
        if action == "erledigt":
            follow_ups.dismiss(sent, by_user=request.user)
            messages.success(request, _("Erledigt: dafür schlage ich keine Erinnerung vor."))
        elif action in ("warten", "spaeter"):
            day = None
            raw = request.POST.get("day", "").strip()
            if raw:
                try:
                    day = timezone.datetime.fromisoformat(raw).date()
                except ValueError:
                    messages.error(request, _("Das Datum ist nicht lesbar."))
                    return redirect("web:follow_ups")
            elif action == "spaeter":
                day = timezone.localdate() + timedelta(days=settings.JEEVES_FOLLOW_UP_DAYS)
            sent = follow_ups.watch(sent, day=day, by_user=request.user)
            messages.success(
                request,
                _("Sehr wohl. Ich fasse am %(day)s nach, wenn bis dahin keine Antwort kommt.")
                % {"day": sent.follow_up_on.strftime("%d.%m.")},
            )
        elif action == "entwerfen":
            follow_ups.draft_now(sent, by_user=request.user)
            messages.success(
                request, _("Ich entwerfe die Erinnerung. Sie kommt zur Freigabe in den Eingang.")
            )
        else:
            raise Http404
    except follow_ups.FollowUpError as exc:
        messages.error(request, FOLLOW_UP_PROBLEMS.get(exc.reason, str(exc)))
    if request.POST.get("next") == "home":
        return redirect("web:home")
    return redirect("web:follow_ups")


@login_required
def mail_new(request):
    """Write a new mail in the app ("Neue Mail", ADR 0077). It becomes the same category C
    proposal as a mail from the chat; Jeeves sends it only after approval."""
    mailboxes = outgoing_mail.senders()
    initial = {}
    research_id = request.GET.get("recherche", "")
    if request.method != "POST" and research_id.isdigit():
        # Prefill from a web research (ADR 0087); the person still picks mailbox and recipient.
        research = get_object_or_404(WebResearch, pk=int(research_id), on_behalf_of=request.user)
        try:
            initial = web_research.mail_initial(research)
        except orchestration.OfferError:
            initial = {}
    form = NewMailForm(request.POST or None, mailboxes=mailboxes, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            proposal = outgoing_mail.propose(
                by_user=request.user,
                kind="new",
                sender=data["sender"],
                to=data["to"],
                subject=data["subject"],
                text=data["text"],
                origin="app",
            )
        except outgoing_mail.OutgoingError as exc:
            form.add_error(None, NEW_MAIL_PROBLEMS.get(exc.reason, exc.message))
        else:
            files = request.FILES.getlist("files")
            try:
                if files:
                    outgoing_mail.attach_uploaded(
                        proposal,
                        files,
                        by_user=request.user,
                        action_index=0,
                        expected_fingerprint=proposal.fingerprint,
                    )
            except approvals.ProposalError as exc:
                # The proposal stands; the files can be attached again on its page.
                _report(request, exc)
            else:
                messages.success(
                    request,
                    _("Noch nicht gesendet: bitte prüfen und freigeben, dann sende ich sie."),
                )
            return redirect("web:proposal", pk=proposal.pk)
    return render(
        request,
        "web/mail_new.html",
        {"nav": "mail", "form": form, "mailboxes": mailboxes},
        status=400 if form.errors else 200,
    )
