"""Push notifications to the person's devices (ADR 0082).

``run`` (schedule ``jeeves:push``, every two minutes) looks at what the app already shows and
pushes only what is new and matters, decided by code, no model:

- ``needs``: a new entry under "Braucht dich" (an open proposal or notice), except Jeeves' own
  health notices and follow-up reminders, which have their own kinds;
- ``health``: a health notice (ADR 0081), i.e. an error of Jeeves itself;
- ``due``: a todo due or up for follow-up today (ADR 0055) and a sent mail whose follow-up day
  has come (ADR 0079);
- ``house``: a problem Home Assistant reports in the house (ADR 0100). The text never names
  the device: one fixed phrase, the device is shown in the app.

Each case is pushed at most once (``PushItem``, one row per key). The first run records what
already waits without a push. While the emergency stop is on, for a kind the person switched
off and while no device is set up, new cases are recorded as not sent, so switching on later
does not flood the phone. During quiet hours nothing is recorded: what is still open when
they end goes out then, several cases of a kind as one push.

The text is short and generic. It never carries a proposal's or notice's title, a mail
subject, a sender or an amount: a push passes Google's or Apple's servers and shows on a
locked screen. The person's own todo text is shown only if they switch it on. A click opens
the case in Jeeves. Sending goes only through ``jeeves.connections.webpush``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import time

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections import webpush
from jeeves.connections.models import SentMail
from jeeves.core.principal import principal

from .models import Autonomy, PushItem, PushSettings, PushSubscription, Todo
from .notices import open_notices, source_label

logger = logging.getLogger(__name__)

NEEDS, HEALTH, DUE, HOUSE = "needs", "health", "due", "house"
KINDS = (NEEDS, HEALTH, DUE, HOUSE)
HEALTH_SOURCE = "health"
HOUSE_SOURCE = "house"
TITLE_MAX = 60


class PushError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class Case:
    kind: str
    keys: list[str]
    body: str
    url: str
    title: str = ""
    new_keys: list[str] = field(default_factory=list)


# --- settings and devices -----------------------------------------------------------------


def settings_for(user) -> PushSettings:
    obj, _created = PushSettings.objects.get_or_create(
        on_behalf_of=user, defaults={"quiet_from": time(22, 0), "quiet_until": time(7, 0)}
    )
    return obj


def update_settings(user, *, by_user, **values) -> PushSettings:
    obj = settings_for(user)
    allowed = {"needs", "health", "due", "house", "show_titles", "quiet_from", "quiet_until"}
    changed = []
    for name, value in values.items():
        if name not in allowed:
            raise ValueError(name)
        if getattr(obj, name) != value:
            setattr(obj, name, value)
            changed.append(name)
    if changed:
        obj.save(update_fields=changed)
        audit.record(
            action="orchestration.push_settings_changed",
            actor_user=by_user,
            on_behalf_of=user,
            details={"fields": sorted(changed)},
        )
    return obj


def device_label(user_agent: str) -> str:
    """ "iPhone · Safari" and the like, from the user agent, by code."""
    ua = user_agent or ""
    if "iPhone" in ua:
        system = "iPhone"
    elif "iPad" in ua:
        system = "iPad"
    elif "Android" in ua:
        system = "Android"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        system = "Mac"
    elif "Windows" in ua:
        system = "Windows"
    elif "Linux" in ua:
        system = "Linux"
    else:
        system = _("Gerät")
    if re.search(r"Edg/", ua):
        browser = "Edge"
    elif re.search(r"Firefox/|FxiOS/", ua):
        browser = "Firefox"
    elif re.search(r"Chrome/|CriOS/", ua):
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"
    else:
        browser = ""
    return f"{system} · {browser}" if browser else system


def subscribe(user, *, endpoint: str, p256dh: str, auth: str, user_agent: str = ""):
    """Add (or refresh) this device. Refused for an endpoint outside the push services."""
    if not webpush.configured():
        raise PushError("not_configured")
    try:
        webpush.check_subscription(endpoint, p256dh, auth)
    except webpush.PushRefused as exc:
        raise PushError("invalid") from exc
    existing = PushSubscription.objects.filter(endpoint=endpoint).first()
    if existing is None and (
        PushSubscription.objects.filter(on_behalf_of=user).count()
        >= settings.JEEVES_PUSH_MAX_DEVICES
    ):
        raise PushError("too_many")
    sub, created = PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "on_behalf_of": user,
            "p256dh": p256dh,
            "auth": auth,
            "label": device_label(user_agent)[:80],
            "failures": 0,
            "last_error": "",
        },
    )
    if created:
        audit.record(
            action="orchestration.push_device_added",
            actor_user=user,
            on_behalf_of=user,
            details={"device": sub.pk, "label": sub.label},
        )
    return sub


def unsubscribe(user, *, pk: int | None = None, endpoint: str = "") -> bool:
    qs = PushSubscription.objects.filter(on_behalf_of=user)
    qs = qs.filter(pk=pk) if pk is not None else qs.filter(endpoint=endpoint)
    sub = qs.first()
    if sub is None:
        return False
    audit.record(
        action="orchestration.push_device_removed",
        actor_user=user,
        on_behalf_of=user,
        details={"device": sub.pk, "label": sub.label},
    )
    sub.delete()
    return True


# --- what is there to push ----------------------------------------------------------------


def _short(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1].rstrip() + "…"


def collect(user, *, show_titles: bool = False) -> list[Case]:
    """Every case that could be pushed right now, with its keys. Read only."""
    today = timezone.localdate()
    home = reverse("web:home") + "#needs"
    cases: list[Case] = []

    proposals = Proposal.objects.filter(on_behalf_of=user, status__in=Proposal.OPEN).exclude(
        skill=settings.JEEVES_FOLLOW_UP_SKILL
    )
    for p in proposals.order_by("created_at", "pk"):
        unclear = p.status == Proposal.Status.UNCLEAR
        cases.append(
            Case(
                NEEDS,
                [f"proposal:{p.pk}"],
                _("Ein Vorschlag ist unklar und wartet auf dich.")
                if unclear
                else _("Ein Vorschlag wartet auf deine Freigabe."),
                reverse("web:proposal", args=[p.pk]),
            )
        )
    for n in open_notices(user).order_by("first_seen_at", "pk"):
        key = f"notice:{n.pk}:{int(n.first_seen_at.timestamp())}"
        if n.source == HEALTH_SOURCE:
            # The check's label (e.g. "Mail-Abruf") is Jeeves' own wording, not content.
            body = n.reason or _("Jeeves meldet eine Störung.")
            cases.append(Case(HEALTH, [key], body, reverse("web:control_room") + "#gesundheit"))
        elif n.source == HOUSE_SOURCE:
            body = (
                _("Im Haus wartet ein Update auf dich.")
                if (n.data or {}).get("kind") == "update"
                else _("Im Haus meldet sich eine Störung.")
            )
            cases.append(Case(HOUSE, [key], body, reverse("web:house")))
        else:
            cases.append(
                Case(NEEDS, [key], _("Neuer Hinweis: %(s)s") % {"s": source_label(n.source)}, home)
            )

    todos = Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN).filter(
        Q(due_on__lte=today) | Q(follow_up_on__lte=today)
    )
    for t in todos.order_by("pk"):
        keys = []
        if t.due_on and t.due_on <= today:
            keys.append(f"todo-due:{t.pk}:{t.due_on.isoformat()}")
        if t.follow_up_on and t.follow_up_on <= today:
            keys.append(f"todo-follow-up:{t.pk}:{t.follow_up_on.isoformat()}")
        follow_up = any(k.startswith("todo-follow-up") for k in keys)
        if show_titles and (t.title or t.text):
            body = _short(t.title or t.text)
        elif follow_up:
            body = _("Eine Aufgabe ist zur Wiedervorlage fällig.")
        else:
            body = _("Eine Aufgabe ist fällig.")
        cases.append(Case(DUE, keys, body, reverse("web:todo", args=[t.pk])))
    for s in SentMail.objects.filter(status=SentMail.Status.WATCHING, follow_up_on__lte=today):
        cases.append(
            Case(
                DUE,
                [f"sent-mail:{s.pk}:{s.follow_up_on.isoformat()}"],
                _("Eine gesendete Mail wartet noch auf Antwort."),
                reverse("web:follow_ups"),
            )
        )
    return cases


# --- when ---------------------------------------------------------------------------------


def in_quiet_hours(prefs: PushSettings, moment=None) -> bool:
    start, end = prefs.quiet_from, prefs.quiet_until
    if start is None or end is None or start == end:
        return False
    now = timezone.localtime(moment).time()
    if start < end:
        return start <= now < end
    return now >= start or now < end  # spans midnight


# --- messages -----------------------------------------------------------------------------

KIND_TITLES = {
    NEEDS: lambda: _("Braucht dich"),
    HEALTH: lambda: _("Jeeves: Störung"),
    DUE: lambda: _("Fällig"),
    HOUSE: lambda: _("Haus"),
}


def _bundle_url(kind: str) -> str:
    if kind == HEALTH:
        return reverse("web:control_room") + "#gesundheit"
    if kind == DUE:
        return reverse("web:home")
    if kind == HOUSE:
        return reverse("web:house")
    return reverse("web:home") + "#needs"


def message(kind: str, cases: list[Case]) -> dict:
    """The payload for one kind: one case gets its own text and link, several one count."""
    if len(cases) == 1:
        case = cases[0]
        return {
            "title": KIND_TITLES[kind](),
            "body": case.body,
            "url": case.url,
            "tag": f"jeeves-{case.keys[0]}",
        }
    n = len(cases)
    bodies = {
        NEEDS: ngettext(
            "%(n)d neuer Eintrag unter „Braucht dich“.",
            "%(n)d neue Einträge unter „Braucht dich“.",
            n,
        ),
        HEALTH: ngettext("%(n)d Störung von Jeeves.", "%(n)d Störungen von Jeeves.", n),
        DUE: ngettext("%(n)d Sache ist heute fällig.", "%(n)d Sachen sind heute fällig.", n),
        HOUSE: ngettext(
            "Im Haus meldet sich %(n)d Störung.", "Im Haus melden sich %(n)d Störungen.", n
        ),
    }
    return {
        "title": KIND_TITLES[kind](),
        "body": bodies[kind] % {"n": n},
        "url": _bundle_url(kind),
        "tag": f"jeeves-{kind}",
    }


def deliver(user, payload: dict) -> dict:
    """One payload to every device of the person. Gone devices are forgotten; a failure is
    counted on the device and never retried."""
    counts = {"ok": 0, "failed": 0, "gone": 0}
    now = timezone.now()
    for sub in PushSubscription.objects.filter(on_behalf_of=user)[
        : settings.JEEVES_PUSH_MAX_DEVICES
    ]:
        try:
            result = webpush.send(sub.endpoint, sub.p256dh, sub.auth, payload)
        except webpush.PushRefused:
            result = webpush.Result(webpush.GONE)
        if result.status == webpush.OK:
            counts["ok"] += 1
            sub.last_sent_at, sub.failures, sub.last_error = now, 0, ""
            sub.save(update_fields=["last_sent_at", "failures", "last_error"])
        elif result.status == webpush.GONE:
            counts["gone"] += 1
            sub.delete()
        else:
            counts["failed"] += 1
            sub.failures += 1
            sub.last_error = str(result.code or "error")[:40]
            sub.save(update_fields=["failures", "last_error"])
    return counts


def send_test(user) -> dict:
    """A test push to every device, on the person's click."""
    if not webpush.configured():
        raise PushError("not_configured")
    if not PushSubscription.objects.filter(on_behalf_of=user).exists():
        raise PushError("no_device")
    counts = deliver(
        user,
        {
            "title": "Jeeves",
            "body": _("Testnachricht: Benachrichtigungen kommen an."),
            "url": reverse("web:push"),
            "tag": "jeeves-test",
        },
    )
    audit.record(
        action="orchestration.push_test",
        actor_user=user,
        on_behalf_of=user,
        details=counts,
    )
    return counts


# --- the run ------------------------------------------------------------------------------


def _record(user, cases: list[Case], state: str, reason: str = "") -> None:
    for case in cases:
        for key in case.new_keys:
            try:
                with transaction.atomic():
                    PushItem.objects.create(
                        on_behalf_of=user, kind=case.kind, key=key, state=state, reason=reason
                    )
            except IntegrityError:
                pass  # recorded by a parallel run


def run() -> dict:
    """One pass (schedule ``jeeves:push``). Returns what happened, per kind."""
    if not webpush.configured():
        return {"configured": False}
    user = principal()
    prefs = settings_for(user)
    cases = collect(user, show_titles=prefs.show_titles)
    known = set(
        PushItem.objects.filter(
            on_behalf_of=user, key__in=[k for c in cases for k in c.keys]
        ).values_list("key", flat=True)
    )
    for case in cases:
        case.new_keys = [k for k in case.keys if k not in known]
    new = [c for c in cases if c.new_keys]

    if prefs.baseline_at is None:
        _record(user, new, PushItem.State.BASELINE)
        prefs.baseline_at = timezone.now()
        prefs.save(update_fields=["baseline_at"])
        return {"baseline": len(new)}
    if not new:
        return {"new": 0}
    if Autonomy.current().paused:
        _record(user, new, PushItem.State.SKIPPED, "paused")
        return {"paused": len(new)}
    if not PushSubscription.objects.filter(on_behalf_of=user).exists():
        _record(user, new, PushItem.State.SKIPPED, "no_device")
        return {"no_device": len(new)}
    off = [c for c in new if not getattr(prefs, c.kind)]
    _record(user, off, PushItem.State.SKIPPED, "off")
    wanted = [c for c in new if getattr(prefs, c.kind)]
    if not wanted:
        return {"off": len(off)}
    if in_quiet_hours(prefs):
        return {"quiet": len(wanted)}  # nothing recorded: sent when quiet hours end

    result = {}
    totals = {"ok": 0, "failed": 0, "gone": 0}
    for kind in KINDS:
        group = [c for c in wanted if c.kind == kind]
        if not group:
            continue
        # Recorded before sending: a crash after the call must not push the case again.
        _record(user, group, PushItem.State.SENT)
        counts = deliver(user, message(kind, group))
        for name, value in counts.items():
            totals[name] += value
        result[kind] = len(group)
    audit.record(
        action="orchestration.push_sent",
        on_behalf_of=user,
        details={"kinds": result, **totals},
    )
    return result
