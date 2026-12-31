"""Matter pages ("Vorgänge", ADR 0065): list, detail, actions and the matter panel other
pages show for a source, todo or proposal.

No business logic here: everything goes through ``jeeves.orchestration.matters`` and the
workflows it hands on to (``matter_writing``, ``matter_points``, ``todos`` ...).
"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.context.models import Matter, MatterItem, Source
from jeeves.orchestration import commitments, matter_points, matter_writing, office, todos
from jeeves.orchestration import matters as matter_service
from jeeves.orchestration import service as orchestration
from jeeves.orchestration.models import Task

from ..forms import (
    KIND_LABELS,
    MatterAttachForm,
    MatterFilesForm,
    MatterForm,
    MatterLetterForm,
    MatterMailForm,
    MatterNoteForm,
    MatterReferenceForm,
    MatterSkillForm,
)
from .common import TODO_PROBLEMS

MATTER_PROBLEMS = {
    "title": gettext_lazy("Ein Vorgang braucht einen Titel."),
    "urn": gettext_lazy("Die Kennung ist keine gültige URN (z. B. kigis:beleg:R-2026-0042)."),
    "reference_title": gettext_lazy("Ein Verweis braucht einen Titel."),
    "note": gettext_lazy("Diese Notiz gibt es an diesem Vorgang nicht."),
    "note_text": gettext_lazy("Eine Notiz braucht einen Text."),
    "note_kind": gettext_lazy("Unbekannte Art der Notiz."),
    "url": gettext_lazy("Als Link geht nur eine https-Adresse."),
    "item": gettext_lazy("Dieses Element gehört nicht zum Vorgang."),
    "not_suggested": gettext_lazy("Der Vorschlag ist schon entschieden."),
    "status": gettext_lazy("Unbekannter Status."),
    "skill": gettext_lazy("Dieser Skill wird für Vorgänge nicht angeboten."),
    "mail": gettext_lazy("Diese Mail gehört nicht zum Vorgang."),
    "no_mail": gettext_lazy("Am Vorgang hängt noch keine Mail, auf die ich antworten könnte."),
    "file": gettext_lazy("Diese Datei gehört nicht zum Vorgang."),
    "no_file": gettext_lazy("Am Vorgang hängt noch keine Datei. Lade das Transkript rechts hoch."),
    "run": gettext_lazy("Dieses Ergebnis gehört nicht zum Vorgang."),
    "point": gettext_lazy("Diesen Punkt gibt es im Ergebnis nicht."),
    "taken": gettext_lazy("Dieser Punkt ist schon übernommen."),
    "running": gettext_lazy("Das läuft schon für diesen Vorgang. Einen Moment bitte."),
    "agira_project": gettext_lazy("Dieses Agira-Projekt kenne ich nicht."),
    "agira_unavailable": gettext_lazy(
        "Agira ist gerade nicht erreichbar oder „list_projects“ ist nicht als lesend eingestuft."
    ),
    "mailbox": gettext_lazy("Bitte ein aktives Postfach wählen."),
    "recipient": gettext_lazy("Der Empfänger ist keine gültige Mailadresse."),
    "sender": gettext_lazy("Unbekannter Absender für den Brief."),
}


# Why a mail written on a matter did not become a proposal (ADR 0108).
MATTER_MAIL_PROBLEMS = {
    "unknown_tool": gettext_lazy(
        "Das Werkzeug zum Senden ist für dieses Postfach nicht eingerichtet (Werkzeuge abrufen "
        "und send_mail bzw. reply_to_mail einstufen)."
    ),
    "mailbox_inactive": gettext_lazy("Das Postfach der Mail ist nicht mehr aktiv."),
    "no_sender": gettext_lazy("Die Mail hat keinen lesbaren Absender."),
    "recipient": gettext_lazy("Der Empfänger ist keine gültige Mailadresse."),
    "subject": gettext_lazy("Es kam kein Betreff zurück."),
    "too_long": gettext_lazy("Der Text ist zu lang."),
}


UPLOAD_PROBLEMS = {
    "too_large": gettext_lazy("zu groß"),
    "empty": gettext_lazy("leer"),
}


MATTER_DONE = {
    "bearbeiten": gettext_lazy("Gespeichert."),
    "status": gettext_lazy("Status gesetzt."),
    "zuordnen": gettext_lazy("Zugeordnet."),
    "verweis": gettext_lazy("Verweis hinzugefügt."),
    "notiz": gettext_lazy("Notiert; sie steht in der Zeitleiste."),
    "notiz-aendern": gettext_lazy("Notiz geändert."),
    "notiz-loeschen": gettext_lazy("Notiz gelöscht."),
    "entfernen": gettext_lazy("Vom Vorgang genommen. Die Quelle selbst bleibt unverändert."),
    "annehmen": gettext_lazy("Zugeordnet."),
    "ablehnen": gettext_lazy("Abgelehnt; ich schlage es diesem Vorgang nicht wieder vor."),
    "skill": gettext_lazy(
        "Sehr wohl, ich sehe mir den Vorgang an. Das Ergebnis steht gleich hier; was nach außen "
        "geht, liegt vorher im Eingang zur Freigabe."
    ),
    "aufgabe": gettext_lazy("Aufgabe angelegt und dem Vorgang zugeordnet; ich qualifiziere sie."),
    "dateien": gettext_lazy("Dateien abgelegt."),
    "agira": gettext_lazy("Agira-Projekt gespeichert."),
    "punkte": gettext_lazy("Übernommen."),
    "problem": gettext_lazy("Support-Fall angelegt; ich arbeite ihn aus."),
    "mail": gettext_lazy(
        "Sehr wohl, ich schreibe die Mail. Sie liegt gleich im Eingang zur Freigabe; gesendet "
        "wird erst, wenn du sie freigibst."
    ),
    "brief": gettext_lazy(
        "Sehr wohl, ich setze den Brief auf. Er steht gleich in der Zeitleiste, als Word zum "
        "Herunterladen."
    ),
}


MATTER_ITEMS_FOUND = 15


def _matter_or_404(request, pk: int):
    matter = matter_service.get(pk, request.user)
    if matter is None:
        raise Http404
    return matter


@login_required
def matters_page(request):
    done = request.GET.get("erledigt") == "1"
    rows = matter_service.overview(request.user, done=done)
    for row in rows:
        row["kind_list"] = [(KIND_LABELS.get(k, k), n) for k, n in row["kinds"].items()]
    return render(
        request,
        "web/matters.html",
        {
            "nav": "matters",
            "rows": rows,
            "done": done,
            "form": MatterForm(),
            "kind_labels": KIND_LABELS,
        },
    )


@login_required
@require_POST
def matter_create(request):
    form = MatterForm(request.POST)
    if not form.is_valid():
        messages.error(request, MATTER_PROBLEMS["title"])
        return redirect("web:matters")
    data = form.cleaned_data
    matter = matter_service.create(
        data["title"], notes=data["notes"], contexts=data["contexts"], by_user=request.user
    )
    return redirect("web:matter", pk=matter.pk)


def _matter_page(request, matter, *, forms_in=None, status=200):
    forms_in = forms_in or {}
    items = matter_service.rows(matter)
    suggested = matter_service.rows(matter, MatterItem.State.SUGGESTED)
    for row in items + suggested:
        row["href"] = _item_href(row)
    results = matter_points.annotate(matter, matter_service.results(matter))
    for row in results:
        for point in row["todos"] + row["problems"]:
            point["href"] = _point_href(point["target"])
    mails = matter_service.mails(matter)
    files = matter_service.files(matter)
    query = (request.GET.get("q") or "").strip()[:500]
    find = (request.GET.get("finden") or "").strip()[:500]
    found = []
    if find:
        here = set(context_matters.source_urns(matter))
        found = [
            hit
            for hit in context.search_sources(find, limit=MATTER_ITEMS_FOUND + len(here))
            if hit.source.urn not in here
        ][:MATTER_ITEMS_FOUND]
    skills = sorted(
        (
            {
                "skill": s,
                "needs_mail": "mail_urn" in (s.input_schema.get("properties") or {}),
                "needs_file": "upload_urn" in (s.input_schema.get("properties") or {}),
            }
            for s in matter_service.candidates()
        ),
        key=lambda entry: (
            entry["needs_mail"] or entry["needs_file"],
            entry["skill"].label.lower(),
        ),
    )
    for row in results:
        row["mail_problem_text"] = MATTER_MAIL_PROBLEMS.get(
            row["mail_problem"], row["mail_problem"]
        )
    return render(
        request,
        "web/matter.html",
        {
            "nav": "matters",
            "matter": matter,
            "commitments": commitments.for_matter(matter),
            "items": items,
            "suggested": suggested,
            "timeline": _with_note_forms(
                matter_service.timeline(items, results, matter_service.notes(matter)),
                forms_in.get("note_edit"),
            ),
            "note_form": forms_in.get("note")
            or MatterNoteForm(prefix="notiz", initial={"day": timezone.localdate()}),
            "stand": matter_service.latest_summary(matter, results),
            "word_brands": office.brands(),
            "word_brand": office.suggested(matter.contexts),
            "running": [r for r in results if r["task"].status in Task.OPEN],
            "skills": skills,
            "mails": mails,
            "files": files,
            "skill_form": MatterSkillForm(mails=mails, files=files),
            "mail_form": forms_in.get("mail") or _matter_mail_form(matter, mails),
            "letter_form": forms_in.get("letter")
            or MatterLetterForm(initial={"sender": matter_writing.suggested_sender(matter)}),
            "query": query,
            "hits": context_matters.search(matter, query) if query else [],
            "find": find,
            "found": found,
            "form": forms_in.get("edit")
            or MatterForm(
                initial={
                    "title": matter.title,
                    "notes": matter.notes,
                    "contexts": ", ".join(matter.contexts or []),
                }
            ),
            "reference_form": forms_in.get("reference") or MatterReferenceForm(),
            "files_form": forms_in.get("files") or MatterFilesForm(),
            "statuses": Matter.Status.choices,
            "kind_labels": KIND_LABELS,
        },
        status=status,
    )


def _with_note_forms(entries, bound=None):
    """Each dated note with its edit form; ``bound`` is a refused one, shown again open."""
    for entry in entries:
        if entry["type"] != "note":
            continue
        note, prefix = entry["note"], f"notiz-{entry['note'].pk}"
        if bound is not None and bound.prefix == prefix:
            entry["form"] = bound
            continue
        when = timezone.localtime(note.occurred_at)
        entry["form"] = MatterNoteForm(
            prefix=prefix,
            initial={
                "kind": note.kind,
                "day": when.date(),
                "at": when.time() if note.has_time else None,
                "text": note.text,
            },
        )
    return entries


def _point_href(urn: str) -> str:
    """Where a taken point opens: its todo or its support case (ADR 0103)."""
    parsed = context_matters.parse(urn) if urn else None
    if parsed is None or not parsed.id.isdigit():
        return ""
    if parsed.type == "todo":
        return reverse("web:todo", args=[int(parsed.id)])
    if parsed.type == "support":
        return reverse("web:support_case", args=[int(parsed.id)])
    return ""


def _item_href(row) -> str:
    """Where an item opens: a todo's page, a source's page in the context, a reference's link."""
    info, item = row["info"], row["item"]
    if info.kind == "todo":
        parsed = context_matters.parse(item.urn)
        if parsed is not None and parsed.id.isdigit():
            return reverse("web:todo", args=[int(parsed.id)])
    if info.known and Source.objects.filter(urn=item.urn).exists():
        return reverse("web:source", args=[item.urn])
    return item.url


def _matter_mail_form(matter, mails, data=None):
    return MatterMailForm(
        data,
        mailboxes=matter_writing.mailboxes(),
        candidates=matter_writing.recipient_candidates(matter),
        mails=mails,
        suggested=matter_writing.suggested_mailbox(matter),
    )


@login_required
def matter_detail(request, pk: int):
    """One matter: all its items, a timeline, a search only within it and skills on it."""
    return _matter_page(request, _matter_or_404(request, pk))


def _item_id(post) -> int:
    value = post.get("item", "")
    return int(value) if value.isdigit() else 0


def _int(value) -> int:
    value = str(value or "")
    return int(value) if value.isdigit() and len(value) < 10 else -1


@login_required
@require_POST
def matter_action(request, pk: int, action: str):
    matter = _matter_or_404(request, pk)
    if action not in MATTER_DONE:
        raise Http404
    user, post = request.user, request.POST
    try:
        if action == "bearbeiten":
            form = MatterForm(post)
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"edit": form}, status=400)
            data = form.cleaned_data
            matter_service.update(
                matter,
                title=data["title"],
                notes=data["notes"],
                contexts=data["contexts"],
                by_user=user,
            )
        elif action == "status":
            matter_service.set_status(matter, post.get("status", ""), by_user=user)
        elif action == "zuordnen":
            urns = [u for u in post.getlist("urn") if u][:MATTER_ITEMS_FOUND]
            matter_service.attach_many(matter, urns, by_user=user)
        elif action == "verweis":
            form = MatterReferenceForm(post)
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"reference": form}, status=400)
            data = form.cleaned_data
            matter_service.attach(
                matter, data["urn"], title=data["title"], url=data["url"], by_user=user
            )
        elif action == "notiz":
            form = MatterNoteForm(post, prefix="notiz")
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"note": form}, status=400)
            matter_service.add_note(matter, **form.cleaned_data, by_user=user)
            messages.success(request, MATTER_DONE[action])
            return redirect(f"{reverse('web:matter', args=[matter.pk])}#zeitleiste")
        elif action == "notiz-aendern":
            note_id = _int(post.get("notiz"))
            form = MatterNoteForm(post, prefix=f"notiz-{note_id}")
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"note_edit": form}, status=400)
            matter_service.edit_note(matter, note_id, **form.cleaned_data, by_user=user)
            messages.success(request, MATTER_DONE[action])
            return redirect(f"{reverse('web:matter', args=[matter.pk])}#zeitleiste")
        elif action == "notiz-loeschen":
            matter_service.delete_note(matter, _int(post.get("notiz")), by_user=user)
        elif action == "entfernen":
            matter_service.detach(matter, _item_id(post), by_user=user)
        elif action in ("annehmen", "ablehnen"):
            matter_service.decide(matter, _item_id(post), accept=action == "annehmen", by_user=user)
            back = post.get("next", "")
            if back == "home":  # decided on the dashboard card: stay there (ADR 0076)
                messages.success(request, MATTER_DONE[action])
                return redirect("web:home")
        elif action == "skill":
            form = MatterSkillForm(
                post, mails=matter_service.mails(matter), files=matter_service.files(matter)
            )
            data = form.cleaned_data if form.is_valid() else {}
            matter_service.start_skill(
                matter,
                post.get("skill", ""),
                mail_urn=data.get("mail") or "",
                upload_urn=data.get("file") or "",
                hint=data.get("hint") or "",
                by_user=user,
            )
        elif action == "dateien":
            form = MatterFilesForm(post, request.FILES)
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"files": form}, status=400)
            _files_messages(
                request, matter_service.add_files(matter, form.cleaned_data["files"], by_user=user)
            )
            return redirect("web:matter", pk=matter.pk)
        elif action == "agira":
            raw = post.get("agira_project", "").strip()
            project_id = int(raw) if raw.isdigit() else None
            if raw and project_id is None:
                raise matter_service.MatterError("Bad project.", reason="agira_project")
            matter_service.set_agira_project(matter, project_id, by_user=user)
        elif action == "aufgabe":
            todo = matter_service.to_todo(matter, by_user=user)
            messages.success(request, MATTER_DONE[action])
            return redirect("web:todo", pk=todo.pk)
        elif action == "punkte":
            # Todos from an analysis's points (ADR 0103): the chosen ones or all.
            chosen = None if post.get("alle") else [_int(v) for v in post.getlist("punkt")]
            made = matter_points.take_todos(matter, _int(post.get("lauf")), chosen, by_user=user)
            if made:
                messages.success(
                    request,
                    ngettext(
                        "%(n)s Aufgabe angelegt und dem Vorgang zugeordnet; ich qualifiziere sie.",
                        "%(n)s Aufgaben angelegt und dem Vorgang zugeordnet; ich qualifiziere sie.",
                        len(made),
                    )
                    % {"n": len(made)},
                )
            else:
                messages.info(request, _("Diese Punkte sind schon als Aufgaben übernommen."))
            return redirect(f"{reverse('web:matter', args=[matter.pk])}#zeitleiste")
        elif action == "mail":
            form = _matter_mail_form(matter, matter_service.mails(matter), post)
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"mail": form}, status=400)
            data = form.cleaned_data
            matter_writing.write_mail(
                matter,
                mailbox=data["mailbox"],
                to=data["to"],
                to_name=data["to_name"],
                reply_to=data.get("reply_to") or "",
                hint=data.get("hint") or "",
                by_user=user,
            )
        elif action == "brief":
            form = MatterLetterForm(post)
            if not form.is_valid():
                return _matter_page(request, matter, forms_in={"letter": form}, status=400)
            data = form.cleaned_data
            matter_writing.write_letter(
                matter,
                sender=data["sender"],
                addressee=data.get("addressee") or "",
                hint=data.get("hint") or "",
                by_user=user,
            )
        elif action == "problem":
            case = matter_points.take_problem(
                matter, _int(post.get("lauf")), _int(post.get("punkt")), by_user=user
            )
            messages.success(request, MATTER_DONE[action])
            return redirect("web:support_case", pk=case.pk)
    except matter_service.MatterError as exc:
        messages.error(request, MATTER_PROBLEMS.get(exc.reason, str(exc)))
    except matter_points.PointError as exc:
        messages.error(request, MATTER_PROBLEMS.get(exc.reason, str(exc)))
    except matter_writing.WritingError as exc:
        messages.error(request, MATTER_PROBLEMS.get(exc.reason, str(exc)))
    except orchestration.OfferError as exc:
        messages.error(request, str(exc))
    except todos.TodoError as exc:
        messages.error(request, TODO_PROBLEMS.get(exc.reason, str(exc)))
    else:
        messages.success(request, MATTER_DONE[action])
    return redirect("web:matter", pk=matter.pk)


def _files_messages(request, outcome: dict) -> None:
    stored = outcome["added"] + outcome["known"]
    if stored:
        messages.success(
            request,
            _("Am Vorgang und im Kontext: %(names)s. Ich lese den Inhalt gleich ein.")
            % {"names": ", ".join(stored)},
        )
    if outcome["removed"]:
        messages.warning(
            request,
            _(
                "Am Vorgang, aber aus dem Kontext entfernt: %(names)s. Auf der Seite der Quelle "
                "kannst du sie wiederherstellen."
            )
            % {"names": ", ".join(outcome["removed"])},
        )
    for name, reason in outcome["refused"]:
        messages.error(
            request,
            _("%(name)s nicht abgelegt: %(why)s.")
            % {"name": name, "why": UPLOAD_PROBLEMS.get(reason, reason)},
        )


@login_required
def matter_agira_projects(request, pk: int):
    """The Agira project picker, loaded only when the person opens it: a page view never
    calls Agira (ADR 0084)."""
    matter = _matter_or_404(request, pk)
    projects = matter_service.agira_projects(request.user)
    return render(
        request,
        "web/_matter_agira.html",
        {
            "matter": matter,
            "projects": projects if isinstance(projects, list) else [],
            "problem": projects if isinstance(projects, str) else "",
        },
    )


def matter_panel(request, urn: str) -> dict:
    """What the source and todo pages show about matters: the matters holding ``urn``, the
    open matters it is suggested to and the form to attach it."""
    matters = matter_service.open_matters(request.user)
    return {
        "urn": urn,
        "holding": context_matters.matters_with(urn).filter(on_behalf_of=request.user),
        "suggested": [
            {"item": item, "matter": item.matter, "percent": matter_service.percent(item)}
            for item in MatterItem.objects.filter(
                urn=urn,
                state=MatterItem.State.SUGGESTED,
                matter__in=matters,
            ).select_related("matter")
        ],
        "form": MatterAttachForm(matters=matters),
    }


@login_required
@require_POST
def matter_attach_source(request):
    """Attach a source (from its page or a todo's page) to an open matter or a new one."""
    urn = request.POST.get("urn", "")
    back = request.POST.get("next", "")
    form = MatterAttachForm(request.POST, matters=matter_service.open_matters(request.user))
    if not form.is_valid():
        messages.error(request, _("Wähl einen Vorgang oder gib einen neuen Titel ein."))
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/")
    data = form.cleaned_data
    try:
        if data["matter"] is not None:
            matter = data["matter"]
            matter_service.attach(matter, urn, by_user=request.user)
        else:
            matter = matter_service.create(data["new_title"], first_urn=urn, by_user=request.user)
    except matter_service.MatterError as exc:
        messages.error(request, MATTER_PROBLEMS.get(exc.reason, str(exc)))
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/")
    messages.success(request, _("Dem Vorgang „%(t)s“ zugeordnet.") % {"t": matter.title})
    return redirect("web:matter", pk=matter.pk)
