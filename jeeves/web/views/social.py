"""Social posts from the person's own website (ADR 0142): settings, "Jetzt vorschlagen" (also for
an article the person picks), and the posts on their proposal page. Everything goes through
``jeeves.orchestration.social_posts``."""

from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from jeeves.approvals import service as approvals
from jeeves.approvals.models import Proposal
from jeeves.orchestration import social_posts as service

from .common import _own_proposals, _report

PROBLEMS = {
    "index_url": gettext_lazy("Die Artikelliste braucht eine öffentliche https-Adresse."),
    "channel": gettext_lazy("Das ist keine gültige Kanal-Kennung."),
    "incomplete": gettext_lazy("Bitte erst Artikelliste und mindestens einen Kanal eintragen."),
    "no_connection": gettext_lazy(
        "Eine Verbindung fehlt oder ist nicht aktiv (Websuche oder Buffer)."
    ),
    "tool_not_classified": gettext_lazy(
        "Ein Werkzeug ist noch nicht eingestuft. Nötig sind fetch_page, get_account und "
        "list_channels (lesend) sowie create_post (schreibend)."
    ),
    "call_failed": gettext_lazy("Der Dienst hat nicht geantwortet. Bitte später noch einmal."),
    "unreadable": gettext_lazy(
        "Buffer hat geantwortet, aber in einer Form, die ich nicht verstehe. So sieht sie aus "
        "(nur Feldnamen, keine Inhalte):"
    ),
    "no_articles": gettext_lazy("In der Artikelliste habe ich keinen Artikel gefunden."),
    "all_used": gettext_lazy(
        "Alle Artikel sind schon verwendet. Sobald ein neuer dazukommt, geht es weiter. Einen "
        "alten kannst du selbst auswählen."
    ),
    "not_listed": gettext_lazy("Dieser Artikel steht nicht mehr in der Artikelliste."),
    "no_skill": gettext_lazy("Für Social-Posts ist kein Skill eingerichtet."),
    "open": gettext_lazy("Es ist schon ein Post in Arbeit oder wartet auf dich."),
    "empty": gettext_lazy("Der Post darf nicht leer sein."),
    "too_long": gettext_lazy(
        "Ein Text ist zu lang (LinkedIn höchstens 3000, Facebook 5000, Instagram 2200 Zeichen)."
    ),
    "hashtags": gettext_lazy("Instagram erlaubt höchstens fünf Hashtags."),
    "no_network": gettext_lazy("Bitte mindestens einen Kanal ausgewählt lassen."),
    "no_image": gettext_lazy("Der Artikel hat noch kein Bild für Instagram."),
}


def _problem(request, exc: service.SocialError) -> None:
    text = str(PROBLEMS.get(exc.reason, exc))
    messages.error(request, f"{text} {exc.detail}" if exc.detail else text)


def _page(request, channels=None, articles=None):
    user = request.user
    row = service.settings_of(user)
    rows = []
    for network, info in service.NETWORKS.items():
        chosen = row.channels.get(network) or {}
        offered = [c for c in channels or [] if c["network"] == network]
        # A saved channel Buffer no longer lists stays selectable: loading must not drop it.
        if chosen and offered and chosen["id"] not in {c["id"] for c in offered}:
            offered.append({**chosen, "disconnected": True})
        rows.append({"key": network, "label": info.label, "chosen": chosen, "offered": offered})
    posts = list(service.history(user))
    return render(
        request,
        "web/social.html",
        {
            "nav": "social",
            "settings": row,
            "posts": posts,
            "open_post": any(not post.settled for post in posts),
            "counts": service.counts(user),
            "networks": rows,
            "loaded": channels is not None,
            "articles": articles,
            "hint_max": service.HINT_MAX,
            "days_min": settings.JEEVES_SOCIAL_DAYS_MIN,
            "days_max": settings.JEEVES_SOCIAL_DAYS_MAX,
        },
    )


@login_required
def social_page(request):
    return _page(request)


@login_required
@require_POST
def social_channels(request):
    """Ask Buffer for the channels, only on this click; the answer is not stored."""
    try:
        channels = service.channels(request.user)
    except service.SocialError as exc:
        _problem(request, exc)
        return redirect("web:social")
    if not channels:
        messages.error(
            request, _("Buffer kennt noch keinen Kanal für LinkedIn, Facebook oder Instagram.")
        )
    return _page(request, channels)


@login_required
@require_POST
def social_articles(request):
    """Read the list of articles, only on this click, so the person can pick one."""
    try:
        articles = service.choices(request.user)
    except service.SocialError as exc:
        _problem(request, exc)
        return redirect("web:social")
    return _page(request, articles=articles)


@login_required
@require_POST
def social_settings(request):
    channels = {}
    for network in service.NETWORKS:
        channel, _sep, name = request.POST.get(f"channel-{network}", "").partition("|")
        channels[network] = {"id": channel, "name": name}
    try:
        service.configure(
            request.user,
            enabled=request.POST.get("enabled") == "on",
            index_url=request.POST.get("index_url", ""),
            channels=channels,
            by_user=request.user,
        )
    except service.SocialError as exc:
        _problem(request, exc)
    else:
        messages.success(request, _("Gespeichert."))
    return redirect("web:social")


@login_required
@require_POST
def social_suggest(request):
    try:
        post = service.suggest(
            request.user,
            article_url=request.POST.get("article", ""),
            hint=request.POST.get("hint", ""),
        )
    except service.SocialError as exc:
        _problem(request, exc)
    else:
        messages.success(
            request,
            _("Sehr wohl. Der Post zu „%(title)s“ kommt gleich in den Eingang.")
            % {"title": post.article_title},
        )
    return redirect("web:social")


@login_required
@require_POST
def social_mark(request):
    """The person posted about this article by hand."""
    try:
        post = service.mark_posted(request.user, request.POST.get("article", ""))
    except service.SocialError as exc:
        _problem(request, exc)
    else:
        messages.success(
            request,
            _("Gemerkt. „%(title)s“ schlage ich nicht mehr von selbst vor.")
            % {"title": post.article_title},
        )
    return redirect("web:social")


@login_required
@require_POST
def social_unmark(request, pk: int):
    service.unmark_posted(request.user, pk)
    return redirect("web:social")


@login_required
@require_POST
def proposal_social(request, pk: int):
    """The posts on their proposal page: save the texts, approve them, or leave drafts in Buffer.
    A network whose box is not ticked is left out when the person decides."""
    proposal = get_object_or_404(_own_proposals(request), pk=pk)
    fingerprint = request.POST.get("fingerprint", "")
    networks = [n for n in service.NETWORKS if request.POST.get(f"use-{n}") == "on"]
    texts = {n: request.POST[f"text-{n}"] for n in service.NETWORKS if f"text-{n}" in request.POST}
    draft = "draft" in request.POST
    deciding = draft or "post" in request.POST
    try:
        if deciding:
            proposal = service.approve(
                proposal,
                by_user=request.user,
                texts=texts,
                networks=networks,
                expected_fingerprint=fingerprint,
                draft_only=draft,
                note=request.POST.get("note", "")[:2000],
            )
        else:
            service.edit(
                proposal, by_user=request.user, texts=texts, expected_fingerprint=fingerprint
            )
    except service.SocialError as exc:
        _problem(request, exc)
    except approvals.ProposalError as exc:
        _report(request, exc)
    else:
        if not deciding:
            messages.success(request, _("Texte gespeichert."))
        elif proposal.status != Proposal.Status.EXECUTED:
            messages.error(
                request,
                _("Freigegeben, aber Buffer hat nicht jeden Post angenommen. Details unten."),
            )
        elif draft:
            messages.success(request, _("Als Entwurf in Buffer abgelegt, nichts veröffentlicht."))
        else:
            messages.success(
                request, _("Freigegeben: Die Posts stehen in der Buffer-Warteschlange.")
            )
    return redirect("web:proposal", pk=pk)
