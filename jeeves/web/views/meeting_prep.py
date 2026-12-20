"""Meetings (ADR 0123): link an appointment, read its preparation, turn notes into follow-ups.
Everything goes through ``jeeves.orchestration.meetings``."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.context.models import Matter
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration import meetings as service
from jeeves.orchestration import outgoing_mail
from jeeves.orchestration.models import CalendarEvent, MeetingPoint


class LinkForm(forms.Form):
    matter = forms.TypedChoiceField(
        label=gettext_lazy("Vorgang"), required=False, coerce=int, empty_value=None
    )
    contacts = forms.CharField(
        label=gettext_lazy("Kontakte"),
        required=False,
        max_length=2000,
        widget=forms.TextInput(
            attrs={"placeholder": gettext_lazy("z. B. anna@example.org, Herr Maier")}
        ),
        help_text=gettext_lazy(
            "Mit Komma getrennt. Nur Adressen finden Mails; Teilnehmer des Termins werden nie "
            "gelesen."
        ),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["matter"].choices = [("", _("— kein Vorgang —"))] + [
            (m.pk, m.title) for m in matter_service.open_matters(user)
        ]


class NotesForm(forms.Form):
    notes = forms.CharField(
        label=gettext_lazy("Notizen"),
        required=False,
        max_length=service.NOTES_MAX,
        widget=forms.Textarea(attrs={"rows": 10}),
    )
    transcript = forms.FileField(label=gettext_lazy("Mitschrift (.vtt, .docx)"), required=False)


class MailForm(forms.Form):
    to = forms.ChoiceField(label=gettext_lazy("An"))
    mailbox = forms.ChoiceField(label=gettext_lazy("Absenden aus"), required=False)
    subject = forms.CharField(label=gettext_lazy("Betreff"), max_length=250)
    text = forms.CharField(
        label=gettext_lazy("Text"), max_length=20000, widget=forms.Textarea(attrs={"rows": 12})
    )

    def __init__(self, *args, recipients=(), mailboxes=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.mailboxes = {str(m.pk): m for m in mailboxes}
        self.fields["to"].choices = [(a, a) for a in recipients]
        self.fields["mailbox"].choices = [("", _("passend zum Vorgang"))] + [
            (str(m.pk), m.address) for m in mailboxes
        ]


SENDER_REASONS = ("ambiguous", "no_match", "no_sender", "unknown_sender")


def _meeting(request, pk: int):
    meeting = service.get(pk, request.user)
    if meeting is None:
        raise Http404
    return meeting


def _event(request, pk: int) -> CalendarEvent:
    return get_object_or_404(CalendarEvent, pk=pk, on_behalf_of=request.user)


@login_required
def meetings_page(request):
    return render(
        request,
        "web/meetings.html",
        {
            "upcoming": service.upcoming(request.user),
            "recent": service.recent(request.user),
        },
    )


@login_required
def meeting_link(request, event_pk: int):
    """Link an appointment (or change its link). A linked appointment shows its preparation."""
    event = _event(request, event_pk)
    meeting = service.for_event(event, request.user)
    if meeting is not None and request.method == "GET" and "aendern" not in request.GET:
        return redirect("web:meeting", pk=meeting.pk)
    if request.method == "POST":
        form = LinkForm(request.POST, user=request.user)
        if form.is_valid():
            matter = None
            if form.cleaned_data["matter"]:
                matter = Matter.objects.filter(
                    pk=form.cleaned_data["matter"], on_behalf_of=request.user
                ).first()
            try:
                meeting = service.link(
                    event,
                    by_user=request.user,
                    matter=matter,
                    contacts=form.cleaned_data["contacts"],
                )
            except service.MeetingError as exc:
                form.add_error(
                    None,
                    _("Bitte einen Vorgang wählen oder einen Kontakt eintragen.")
                    if exc.reason == "empty"
                    else _("Höchstens zehn Kontakte."),
                )
            else:
                messages.success(request, _("Termin verknüpft."))
                return redirect("web:meeting", pk=meeting.pk)
        status = 400
    else:
        initial = {}
        if meeting is not None:
            initial = {"matter": meeting.matter_id, "contacts": ", ".join(meeting.contacts)}
        form = LinkForm(initial=initial, user=request.user)
        status = 200
    return render(
        request,
        "web/meeting_link.html",
        {"event": event, "meeting": meeting, "form": form},
        status=status,
    )


def _page(request, meeting, *, notes_form=None, mail_form=None, status=200):
    service.refresh(meeting)
    draft = service.mail_draft(meeting)
    mailboxes = outgoing_mail.senders()
    if mail_form is None:
        mail_form = MailForm(
            initial={"subject": draft["subject"], "text": draft["text"]},
            recipients=draft["recipients"],
            mailboxes=mailboxes,
        )
    return render(
        request,
        "web/meeting.html",
        {
            "meeting": meeting,
            "event": service.event_of(meeting),
            "prep": service.preparation(meeting),
            "points": service.points(meeting),
            "notes_form": notes_form or NotesForm(initial={"notes": meeting.notes}),
            "mail_form": mail_form,
            "draft": draft,
        },
        status=status,
    )


@login_required
def meeting_detail(request, pk: int):
    return _page(request, _meeting(request, pk))


@login_required
@require_POST
def meeting_notes(request, pk: int):
    meeting = _meeting(request, pk)
    form = NotesForm(request.POST, request.FILES)
    if not form.is_valid():
        return _page(request, meeting, notes_form=form, status=400)
    notes = form.cleaned_data["notes"]
    transcript_urn = ""
    upload = form.cleaned_data["transcript"]
    try:
        if upload is not None:
            transcript_urn, text = service.read_transcript(upload, by_user=request.user)
            notes = f"{notes}\n\n{text}".strip() if notes else text
        result = service.save_notes(
            meeting, notes, by_user=request.user, transcript_urn=transcript_urn
        )
    except service.MeetingError as exc:
        reason = {
            "kind": _("Nur .vtt- oder .docx-Dateien."),
            "unreadable": _("Die Mitschrift ließ sich nicht lesen."),
            "too_long": _("Die Notizen sind zu lang."),
        }.get(exc.reason, _("Die Datei wurde abgelehnt."))
        form.add_error(None, reason)
        return _page(request, meeting, notes_form=form, status=400)
    messages.success(
        request,
        _("Notizen gespeichert: %(n)s Punkte, davon %(new)s neu.")
        % {"n": result["points"], "new": result["created"]},
    )
    return redirect("web:meeting", pk=meeting.pk)


@login_required
@require_POST
def meeting_point(request, pk: int, point_pk: int, action: str):
    meeting = _meeting(request, pk)
    point = get_object_or_404(MeetingPoint, pk=point_pk, meeting=meeting)
    try:
        if action == "uebernehmen":
            service.take(
                point, by_user=request.user, counterparty=request.POST.get("who", "")[:200]
            )
        elif action == "verwerfen":
            service.dismiss(point, by_user=request.user)
        else:
            raise Http404
    except service.MeetingError as exc:
        messages.error(
            request,
            _("Bei einer Zusage bitte eintragen, wer beteiligt ist.")
            if exc.reason == "who"
            else _("Das ging nicht."),
        )
    return redirect(reverse("web:meeting", args=[meeting.pk]) + "#punkte")


@login_required
@require_POST
def meeting_mail(request, pk: int):
    meeting = _meeting(request, pk)
    draft = service.mail_draft(meeting)
    mailboxes = outgoing_mail.senders()
    form = MailForm(request.POST, recipients=draft["recipients"], mailboxes=mailboxes)
    if not form.is_valid():
        return _page(request, meeting, mail_form=form, status=400)
    data = form.cleaned_data
    mailbox = form.mailboxes.get(data["mailbox"] or "")
    try:
        proposal = service.propose_mail(
            meeting,
            by_user=request.user,
            to=data["to"],
            subject=data["subject"],
            text=data["text"],
            sender=mailbox.address if mailbox else "",
        )
    except service.MeetingError:
        form.add_error("to", _("Nur Kontakte dieser Besprechung."))
        return _page(request, meeting, mail_form=form, status=400)
    except outgoing_mail.OutgoingError as exc:
        form.add_error(
            "mailbox" if exc.reason in SENDER_REASONS else None,
            _("Bitte das Postfach wählen.")
            if exc.reason in SENDER_REASONS
            else _("Die Mail ließ sich nicht vorschlagen."),
        )
        return _page(request, meeting, mail_form=form, status=400)
    messages.success(request, _("Mail vorgeschlagen: Sie geht erst nach deiner Freigabe hinaus."))
    return redirect("web:proposal", pk=proposal.pk)
