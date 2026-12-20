"""People, organizations and projects (ADR 0125): list, customer view, review, merge, split.
Everything goes through ``jeeves.orchestration.entities``."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.context import entities as entity_read
from jeeves.context.models import Entity, EntityRelation
from jeeves.orchestration import entities as service
from jeeves.orchestration.models import Commitment

ERRORS = {
    "context": gettext_lazy("Bitte mindestens einen Kontext angeben."),
    "identifier_taken": gettext_lazy("Diese Kennung gehört schon zu einem anderen Eintrag."),
    "kind": gettext_lazy("Das passt nicht zur Art des Eintrags."),
    "no_connection": gettext_lazy("Die KiGis-Verbindung ist nicht aktiv."),
    "tool": gettext_lazy("Das KiGis-Werkzeug partner_abrufen ist nicht als lesend eingestuft."),
    "kigis_failed": gettext_lazy("KiGis hat nicht geantwortet."),
    "kigis_error": gettext_lazy("KiGis kennt diesen Partner nicht."),
    "partner_id": gettext_lazy("Bitte Partnernummer, Name oder KiGis-ID angeben."),
    "search_tool": gettext_lazy(
        "Das KiGis-Werkzeug partner_suchen ist nicht als lesend eingestuft. Stufe es unter "
        "Verbindungen ein, oder gib die KiGis-ID des Partners an."
    ),
    "agira_unavailable": gettext_lazy("Agira ist gerade nicht erreichbar."),
    "agira_project": gettext_lazy("Agira kennt dieses Projekt nicht."),
    "email": gettext_lazy("Das ist keine Mailadresse."),
    "empty": gettext_lazy("Wähle aus, was zum neuen Eintrag wandert."),
}


def _error(request, exc: service.EntityError) -> None:
    messages.error(request, ERRORS.get(exc.reason, _("Das ging nicht.")))


class EntityForm(forms.Form):
    kind = forms.ChoiceField(label=gettext_lazy("Art"), choices=Entity.Kind.choices)
    name = forms.CharField(label=gettext_lazy("Name"), max_length=service.NAME_MAX)
    context = forms.CharField(
        label=gettext_lazy("Kontext"),
        max_length=500,
        help_text=gettext_lazy("z. B. perculasoft, gds. Mehrere mit Komma getrennt."),
    )
    emails = forms.CharField(
        label=gettext_lazy("Mailadressen"),
        required=False,
        max_length=2000,
        help_text=gettext_lazy("Mit Komma getrennt."),
    )


class ImportForm(forms.Form):
    partner_id = forms.CharField(
        label=gettext_lazy("Partnernummer, Name oder KiGis-ID"), max_length=100
    )
    context = forms.CharField(label=gettext_lazy("Kontext"), max_length=service.CONTEXT_MAX)


def _entity(request, pk: int) -> Entity:
    entity = service.get(pk, request.user)
    if entity is None:
        raise Http404
    return entity


@login_required
def entities_page(request):
    return render(request, "web/entities.html", _page(request))


def _page(request, **extra) -> dict:
    context = (request.GET.get("kontext") or "").strip().lower()
    kind = request.GET.get("art") or ""
    query = (request.GET.get("q") or "").strip()[:100]
    if kind not in Entity.Kind.values:
        kind = ""
    contexts = service.known_contexts(request.user)
    initial = {"context": context or (contexts[0] if contexts else "")}
    return {
        "nav": "entities",
        "entities": service.listing(request.user, context=context, kind=kind, query=query)[:200],
        "contexts": contexts,
        "context": context,
        "kind": kind,
        "query": query,
        "kinds": Entity.Kind.choices,
        "form": EntityForm(initial=initial),
        "import_form": ImportForm(initial=initial),
    } | extra


@login_required
@require_POST
def entity_create(request):
    form = EntityForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Bitte Art, Name und Kontext angeben."))
        return redirect("web:entities")
    try:
        entity = service.create(
            by_user=request.user,
            kind=form.cleaned_data["kind"],
            name=form.cleaned_data["name"],
            context=form.cleaned_data["context"],
            emails=form.cleaned_data["emails"].split(","),
        )
    except service.EntityError as exc:
        _error(request, exc)
        return redirect("web:entities")
    return redirect("web:entity", pk=entity.pk)


@login_required
@require_POST
def entity_import(request):
    form = ImportForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("Bitte Partner-ID und Kontext angeben."))
        return redirect("web:entities")
    reference = form.cleaned_data["partner_id"].strip()
    try:
        hits = service.find_kigis_partners(reference, by_user=request.user)
        if not hits:
            messages.error(
                request, _("KiGis findet keinen Partner zu „%(ref)s“.") % {"ref": reference}
            )
            return redirect("web:entities")
        if len(hits) > 1:
            return render(
                request,
                "web/entities.html",
                _page(
                    request,
                    kigis_choices=hits,
                    kigis_reference=reference,
                    kigis_context=form.cleaned_data["context"],
                ),
            )
        result = service.import_kigis_partner(
            hits[0].id,
            context=form.cleaned_data["context"],
            by_user=request.user,
        )
    except service.EntityError as exc:
        _error(request, exc)
        return redirect("web:entities")
    messages.success(
        request,
        _(
            "Aus KiGis gelesen: %(created)s neu, %(reused)s wiedererkannt, %(relations)s neue "
            "Beziehungen, %(suggestions)s mögliche Dubletten. Bitte prüfen."
        )
        % {
            "created": result.created,
            "reused": result.reused,
            "relations": result.relations,
            "suggestions": result.suggestions,
        },
    )
    return redirect("web:entity", pk=result.entity.pk)


@login_required
def entity_detail(request, pk: int):
    entity = _entity(request, pk)
    shown = entity_read.root(entity)
    if shown.pk != entity.pk:
        messages.info(
            request, _("Dieser Eintrag ist mit „%(name)s“ zusammengeführt.") % {"name": shown.name}
        )
        return redirect("web:entity", pk=shown.pk)
    view = service.overview(entity, request.user)
    candidates = service.listing(request.user).exclude(pk=entity.pk).order_by("kind", "name")[:300]
    agira_projects, agira_error = None, ""
    if entity.kind == Entity.Kind.PROJECT and "agira" in request.GET:
        answer = service.agira_projects(request.user)
        agira_projects, agira_error = ([], answer) if isinstance(answer, str) else (answer, "")
    linked = {row["commitment"].pk for row in view["promises"] if not row["suggested"]}
    open_promises = (
        Commitment.objects.filter(on_behalf_of=request.user, status__in=Commitment.OPEN)
        .exclude(pk__in=linked)
        .order_by("due_on", "pk")[:100]
    )
    return render(
        request,
        "web/entity.html",
        {
            "nav": "entities",
            **view,
            "candidates": candidates,
            "relation_choices": [
                (value, label)
                for value, label in EntityRelation.Relation.choices
                if value in service.RELATION_KINDS
                and service.RELATION_KINDS[value][0] == entity.kind
            ],
            "open_promises": open_promises,
            "agira_projects": agira_projects,
            "agira_error": agira_error,
        },
    )


@login_required
@require_POST
def entity_action(request, pk: int, action: str):
    entity = _entity(request, pk)
    post = request.POST
    try:
        if action == "bestaetigen":
            service.confirm(entity, by_user=request.user)
        elif action == "bearbeiten":
            service.edit(
                entity,
                by_user=request.user,
                name=post.get("name", ""),
                notes=post.get("notes", ""),
                contexts=post.get("contexts") if "contexts" in post else None,
            )
        elif action == "mail":
            service.add_email(entity, post.get("email", ""), by_user=request.user)
        elif action == "beziehung":
            target = service.get(int(post.get("target") or 0), request.user)
            if target is None:
                raise Http404
            service.relate(entity, post.get("relation", ""), target, by_user=request.user)
        elif action == "zusage":
            commitment = Commitment.objects.filter(
                pk=int(post.get("commitment") or 0), on_behalf_of=request.user
            ).first()
            if commitment is None:
                raise Http404
            service.link_item(entity, str(commitment.urn), by_user=request.user)
        elif action == "agira":
            service.link_agira_project(entity, int(post.get("project") or 0), by_user=request.user)
        elif action == "zusammenfuehren":
            other = service.get(int(post.get("other") or 0), request.user)
            if other is None:
                raise Http404
            entity = service.merge(other, entity, by_user=request.user)
        elif action == "loesen":
            service.unlink_item(entity, post.get("item", ""), by_user=request.user)
        elif action == "loeschen":
            if post.get("sure") != "on":
                messages.error(request, _("Bitte bestätige das Löschen."))
                return redirect("web:entity", pk=entity.pk)
            name = entity_read.root(entity).name
            service.delete(entity, by_user=request.user)
            messages.success(request, _("„%(name)s“ ist gelöscht.") % {"name": name})
            return redirect("web:entities")
        elif action == "trennen":
            service.unmerge(_entity(request, int(post.get("merged") or 0)), by_user=request.user)
        elif action == "aufteilen":
            new = service.split(
                entity,
                name=post.get("name", ""),
                identifier_ids=post.getlist("identifier"),
                relation_ids=post.getlist("relation"),
                by_user=request.user,
            )
            messages.success(request, _("Aufgeteilt. Das ist der neue Eintrag."))
            return redirect("web:entity", pk=new.pk)
        else:
            raise Http404
    except service.EntityError as exc:
        _error(request, exc)
    except ValueError:
        raise Http404 from None
    return redirect("web:entity", pk=entity.pk)


@login_required
@require_POST
def entity_relation(request, pk: int, relation_pk: int, action: str):
    entity = _entity(request, pk)
    if action not in ("bestaetigen", "verwerfen"):
        raise Http404
    try:
        service.decide(relation_pk, confirm=action == "bestaetigen", by_user=request.user)
    except service.EntityError as exc:
        _error(request, exc)
    return redirect("web:entity", pk=entity_read.root(entity).pk)
