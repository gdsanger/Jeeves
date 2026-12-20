"""The morning briefing (ADR 0080).

``run_briefing`` (schedule ``jeeves:briefing``, weekdays at 8 in Europe/Berlin by default) puts
together what the dashboard already shows into one short overview of the day: appointments,
todos due or up for follow-up, what needs the person ("Braucht dich"), proposals that expire,
unread info mail, the KiGis and Agira boards and whatever is wrong with Jeeves itself. Code
builds it from the snapshots the other jobs keep; there is no model call and no call to a
business application, so the briefing costs nothing and never waits for a host.

It is stored once per day (``Briefing``) and shown in the app. If ``JEEVES_BRIEFING_MAILBOX`` is
set, the same overview goes as plain text to Christian himself, **without approval**: the one
exception to "every write is approved in the app", decided by Christian on 14.12. It is bounded
by code so that it stays exactly that:

- the sending mailbox and the one recipient come from settings, never from a model or a request;
- the recipient must itself be the address of one of Jeeves' mailboxes, so the mail can only
  reach Christian;
- it goes through the tool gate (built-in tool ``send_mail``, classified *write*, daily write
  limit, audit), at most once per day, and a failed mail is never retried;
- while the emergency stop is on, no mail is sent (the briefing stays in the app).

The mail lands in a watched mailbox; ``is_own_mail`` lets the mail intake skip it, so the mail
butler does not triage Jeeves' own briefing.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections.mcp_client import McpError
from jeeves.connections.models import Mailbox
from jeeves.connections.tools import ToolRefused, call_tool
from jeeves.core.principal import principal

from . import commitments, dashboard, day_plan, health, house, info, notices
from .models import Autonomy, Briefing

logger = logging.getLogger(__name__)

TOOL = "send_mail"
SHOWN = 5  # items listed per section; the rest is counted
# How far back a sent briefing is recognised in the inbox (mail can arrive late).
OWN_MAIL_DAYS = 3


# --- Composing ------------------------------------------------------------------------------


def _event_time(row: dict) -> str:
    if row["mode"] == "all_day":
        return _("ganztägig")
    if row["mode"] == "until":
        return _("bis %(t)s") % {"t": f"{row['end']:%H:%M}"}
    if row["mode"] == "from":
        return _("ab %(t)s") % {"t": f"{row['start']:%H:%M}"}
    return f"{row['start']:%H:%M}–{row['end']:%H:%M}"


def _events(day: dict) -> list[dict]:
    return [
        {
            "time": _event_time(row),
            "title": row["event"].title or _("Belegt"),
            "location": row["event"].location,
            "source": row["source"],
            "free": row["free"],
            "join_url": row["event"].join_url,
            "url": row["event"].url,
        }
        for row in day["events"]
    ]


def _todos(day: dict) -> list[dict]:
    rows = []
    for row in day["todos"]:
        todo = row["todo"]
        if row["overdue"]:
            note = _("überfällig seit %(d)s") % {"d": f"{todo.due_on:%d.%m.}"}
        elif row["due"]:
            note = _("fällig heute")
        elif row["follow_up_since"]:
            note = _("Wiedervorlage seit %(d)s") % {"d": f"{row['follow_up_since']:%d.%m.}"}
        else:
            note = _("Wiedervorlage")
        rows.append(
            {
                "title": todo.title,
                "note": note,
                "overdue": bool(row["overdue"]),
                "high": todo.priority == 1,
                "path": reverse("web:todo", args=[todo.pk]),
            }
        )
    return rows


def _commitment_line(row: dict) -> str:
    if row["mine"]:
        line = _("%(what)s, zugesagt an %(who)s") % {"what": row["title"], "who": row["who"]}
    else:
        line = _("%(what)s, erwartet von %(who)s") % {"what": row["title"], "who": row["who"]}
    if row["overdue"]:
        day = date.fromisoformat(row["due"])
        line += " · " + _("überfällig seit %(d)s") % {"d": f"{day:%d.%m.}"}
    else:
        line += " · " + _("fällig heute")
    return line


def _needs(user) -> dict:
    proposals = Proposal.objects.filter(on_behalf_of=user, status__in=Proposal.OPEN)
    # House problems have their own section (ADR 0100).
    open_notices = notices.open_notices(user).exclude(source=house.PROBLEM_SOURCE)
    items = [
        {"title": p.title, "path": reverse("web:proposal", args=[p.pk])}
        for p in proposals.order_by("created_at")[:SHOWN]
    ]
    items += [
        {"title": n.title, "path": n.url or reverse("web:inbox")}
        for n in open_notices[: max(SHOWN - len(items), 0)]
    ]
    return {
        "proposals": proposals.count(),
        "notices": open_notices.count(),
        "items": items,
    }


def _expiring(day: dict) -> list[dict]:
    return [
        {
            "title": row["proposal"].title,
            "time": f"{timezone.localtime(row['proposal'].expires_at):%H:%M}",
            "path": reverse("web:proposal", args=[row["proposal"].pk]),
        }
        for row in day["proposals"]
    ]


def _money(value: Decimal) -> str:
    return formats.number_format(value, decimal_pos=2, use_l10n=True, force_grouping=True)


def _kwh(value: Decimal) -> str:
    return formats.number_format(value, decimal_pos=0, use_l10n=True, force_grouping=True)


def _kigis(board) -> dict | None:
    if not board["configured"]:
        return None
    # Per currency, never added across currencies (ADR 0112). Briefings stored before that
    # hold "invoice_sum"/"invoice_overdue_sum" in euros instead; see kigis_amounts().
    return {
        "invoices": board["invoice_count"],
        "invoices_overdue": board["invoice_overdue"],
        "totals": [
            {
                "currency": t["currency"],
                "label": t["label"],
                "count": t["count"],
                "sum": _money(t["sum"]),
            }
            for t in board["invoice_totals"]
        ],
        "overdue_totals": [
            {
                "currency": t["currency"],
                "label": t["label"],
                "count": t["overdue_count"],
                "sum": _money(t["overdue_sum"]),
            }
            for t in board["invoice_overdue_totals"]
        ],
        "currency_missing": board["invoice_currency_missing"],
        "tasks": board["task_count"],
        "tasks_overdue": board["task_overdue"],
    }


def kigis_amounts(kigis: dict, *, overdue: bool = False) -> str:
    """The open (or overdue) amounts of a stored briefing as one line, "1.000,00 € + 500,00 USD".

    A group without a currency says so instead of borrowing one. A briefing stored before
    ADR 0112 has a single euro sum and is shown as it was written.
    """
    if "totals" not in kigis:
        legacy = kigis.get("invoice_overdue_sum" if overdue else "invoice_sum")
        return f"{legacy} €" if legacy else ""
    parts = [
        f"{t['sum']} {t['label']}" if t.get("currency") else f"{t['sum']} ({_('Währung fehlt')})"
        for t in kigis.get("overdue_totals" if overdue else "totals") or []
    ]
    return " + ".join(parts)


def _agira(board) -> dict | None:
    if not board["configured"]:
        return None
    return {
        "running": board["running_count"],
        "queued": board["queued_count"],
        "attention": board["attention"],
        "active": board["active_count"],
    }


def _freshness(*boards) -> list[dict]:
    """How fresh each source is, one row per KiGis watch, Agira watch and calendar (ADR 0113),
    judged now from the stored read state. Briefings stored before have no such list."""
    return [
        {
            "label": r["label"],
            "state": r["state"],
            "message": r["message"],
            "warn": r["warn"],
            "path": r["path"],
        }
        for board in boards
        for r in board["freshness"]
    ]


def _house(user) -> dict | None:
    """What Home Assistant reports (ADR 0100): problems, available updates and a new energy
    report (built in the last week). ``None`` when the house is not connected."""
    board = house.overview(user)
    if not board["configured"]:
        return None
    report = house.latest_report(user, within_days=7)
    energy = None
    if report is not None:
        energy = {
            "title": str(report.title),
            "import_kwh": _kwh(report.import_kwh),
            "export_kwh": _kwh(report.export_kwh) if report.export_kwh is not None else None,
            "balance": _money(report.balance) if report.balance is not None else None,
            "path": reverse("web:house") + "#energie",
        }
    return {
        "problems": [
            {"title": n.title, "reason": n.reason, "path": reverse("web:house")}
            for n in board["problems"][:SHOWN]
        ],
        "problem_count": len(board["problems"]),
        "updates": len(board["updates"]),
        "energy": energy,
    }


def health_lines() -> list[str]:
    """What is wrong with Jeeves itself, as short sentences. Empty when all is well.

    The findings of Jeeves' own health checks as last stored (ADR 0081: mail sync, logins,
    write limits, budget, embeddings, schedules, deploy), plus the AI's last call and the
    backup from the systems panel. Nothing is probed here."""
    checks = health.overview()
    problems = []
    if checks["stale"]:
        problems.append(
            _("Die Selbstprüfung lief zuletzt %(t)s: der Worker steht vermutlich.")
            % {"t": f"{timezone.localtime(checks['checked_at']):%d.%m. %H:%M}"}
        )
    for row in checks["problems"]:
        problems.append(f"{row.label}: {row.reason}" if row.reason else row.label)
    systems = dashboard.systems()
    if systems["ai"] == "warn":
        problems.append(_("Der letzte KI-Aufruf ist fehlgeschlagen."))
    backup = systems["backup"]
    if backup["state"] == "warn":
        problems.append(_("Die Datensicherung ist fehlgeschlagen oder veraltet."))
    elif backup["state"] == "off":
        problems.append(_("Die Datensicherung ist nicht eingerichtet."))
    return problems


def _headline(content: dict) -> str:
    parts = []
    if content["events"]:
        n = len(content["events"])
        parts.append(ngettext("%(n)d Termin", "%(n)d Termine", n) % {"n": n})
    if content["todos"]:
        n = len(content["todos"])
        parts.append(ngettext("%(n)d Aufgabe", "%(n)d Aufgaben", n) % {"n": n})
    if content.get("commitments"):
        n = len(content["commitments"])
        parts.append(ngettext("%(n)d Zusage", "%(n)d Zusagen", n) % {"n": n})
    needs = content["needs"]["proposals"] + content["needs"]["notices"]
    needs += (content.get("house") or {}).get("problem_count", 0)
    if needs:
        parts.append(
            ngettext("%(n)d Sache braucht dich", "%(n)d Sachen brauchen dich", needs) % {"n": needs}
        )
    if not parts:
        return _("Heute steht nichts an, und nichts wartet auf dich.")
    if len(parts) == 1:
        return _("Heute: %(a)s.") % {"a": parts[0]}
    return _("Heute: %(a)s und %(b)s.") % {"a": ", ".join(parts[:-1]), "b": parts[-1]}


def compose(user, *, today: date | None = None) -> dict:
    """The briefing of today as plain data (stored as ``Briefing.content``). Read only."""
    today = today or timezone.localdate()
    agenda = dashboard.agenda(user, days=1)
    day = agenda["days"][0]
    board = info.board(user)
    kigis, agira = dashboard.kigis(user), dashboard.agira(user)
    content = {
        "day": today.isoformat(),
        "events": _events(day),
        "calendars": agenda["calendars"],
        "todos": _todos(day),
        "commitments": commitments.briefing_rows(user, today),
        "priorities": day_plan.briefing_rows(user, today),
        "needs": _needs(user),
        "expiring": _expiring(day),
        "info": {"count": board["count"], "hints": board["hints"]},
        "kigis": _kigis(kigis),
        "agira": _agira(agira),
        "house": _house(user),
        "freshness": _freshness(kigis, agira, agenda),
        "health": health_lines(),
        "paused": Autonomy.current().paused,
    }
    content["headline"] = _headline(content)
    return content


# --- Storing --------------------------------------------------------------------------------


def today_for(user) -> Briefing | None:
    return Briefing.objects.filter(on_behalf_of=user, day=timezone.localdate()).first()


def create(user, *, refresh: bool = False) -> tuple[Briefing, bool]:
    """Today's briefing, built now if there is none. ``refresh`` rebuilds its content (a click
    in the app); it never mails again."""
    today = timezone.localdate()
    briefing = Briefing.objects.filter(on_behalf_of=user, day=today).first()
    if briefing is not None and not refresh:
        return briefing, False
    content = compose(user, today=today)
    if briefing is None:
        try:
            with transaction.atomic():
                briefing = Briefing.objects.create(
                    on_behalf_of=user, day=today, content=content, created_at=timezone.now()
                )
        except IntegrityError:  # built by the schedule and a click at the same moment
            return Briefing.objects.get(on_behalf_of=user, day=today), False
        created = True
    else:
        briefing.content, briefing.created_at = content, timezone.now()
        briefing.save(update_fields=["content", "created_at"])
        created = False
    audit.record(
        action="orchestration.briefing_created",
        on_behalf_of=user,
        object_urn=briefing.urn,
        details={"day": today.isoformat(), "refresh": refresh},
    )
    return briefing, created


def mark_read(briefing: Briefing) -> None:
    if briefing.read_at is None:
        briefing.read_at = timezone.now()
        briefing.save(update_fields=["read_at"])


# --- Mail -----------------------------------------------------------------------------------


def _mailbox() -> Mailbox | None:
    address = settings.JEEVES_BRIEFING_MAILBOX.strip()
    if not address:
        return None
    return (
        Mailbox.objects.select_related("connection")
        .filter(address__iexact=address, enabled=True, connection__enabled=True)
        .first()
    )


def recipient(mailbox: Mailbox) -> str:
    """The one recipient: the setting, else the sending mailbox. Only an address of one of
    Jeeves' own mailboxes is accepted, so the mail can only go to Christian."""
    to = (settings.JEEVES_BRIEFING_MAIL_TO or mailbox.address).strip()
    return to if Mailbox.objects.filter(address__iexact=to).exists() else ""


def subject(day: date) -> str:
    weekday = formats.date_format(day, "l")
    return _("Jeeves · Briefing %(weekday)s, %(date)s") % {
        "weekday": weekday,
        "date": f"{day:%d.%m.%Y}",
    }


def _link(path: str) -> str:
    return path if path.startswith("http") else f"{settings.JEEVES_BASE_URL}{path}"


def text(content: dict) -> str:
    """The briefing as plain text for the mail. Titles only, no mail bodies."""
    lines = [content["headline"], ""]

    def section(title: str, rows: list[str], more: int = 0) -> None:
        if not rows:
            return
        lines.append(title)
        lines.extend(f"- {row}" for row in rows)
        if more > 0:
            lines.append("- " + _("und %(n)d weitere") % {"n": more})
        lines.append("")

    events = content["events"]
    section(
        _("Termine"),
        [
            f"{e['time']}  {e['title']}" + (f" ({e['location']})" if e["location"] else "")
            for e in events
        ],
    )
    todos = content["todos"]
    section(
        _("Aufgaben"),
        [f"{t['title']} · {t['note']}" for t in todos[:SHOWN]],
        len(todos) - SHOWN,
    )
    section(
        _("Vorschlag für heute"),
        [
            (f"{p['time']}  " if p["time"] else "") + p["title"]
            for p in content.get("priorities") or []
        ],
    )
    section(
        _("Zusagen"),
        [_commitment_line(c) for c in content.get("commitments") or []],
    )
    needs = content["needs"]
    total = needs["proposals"] + needs["notices"]
    section(
        _("Braucht dich"),
        [f"{n['title']}  {_link(n['path'])}" for n in needs["items"]],
        total - len(needs["items"]),
    )
    section(
        _("Freigabe endet heute"),
        [f"{p['time']}  {p['title']}" for p in content["expiring"]],
    )
    extra = []
    if content["info"]["count"]:
        extra.append(
            ngettext(
                "%(n)d Info-Mail ungelesen", "%(n)d Info-Mails ungelesen", content["info"]["count"]
            )
            % {"n": content["info"]["count"]}
        )
    kigis = content.get("kigis")
    if kigis and kigis["invoices"]:
        line = _("KiGis: %(n)d offene Rechnungen, %(sum)s") % {
            "n": kigis["invoices"],
            "sum": kigis_amounts(kigis),
        }
        if kigis["invoices_overdue"]:
            line += ", " + _("davon %(n)d überfällig (%(sum)s)") % {
                "n": kigis["invoices_overdue"],
                "sum": kigis_amounts(kigis, overdue=True),
            }
        if kigis.get("currency_missing"):
            line += ", " + ngettext(
                "%(n)d ohne Währung, bitte in KiGis prüfen",
                "%(n)d ohne Währung, bitte in KiGis prüfen",
                kigis["currency_missing"],
            ) % {"n": kigis["currency_missing"]}
        extra.append(line)
    agira = content.get("agira")
    if agira and (agira["running"] or agira["queued"] or agira["attention"]):
        extra.append(
            _("Agira: %(r)d Jobs laufen, %(q)d warten, %(a)d brauchen dich")
            % {"r": agira["running"], "q": agira["queued"], "a": agira["attention"]}
        )
    section(_("Außerdem"), extra)
    home = content.get("house")
    if home:
        rows = [f"{p['title']}: {p['reason']}" for p in home["problems"]]
        more = home["problem_count"] - len(home["problems"])
        if home["updates"]:
            rows.append(
                ngettext("%(n)d Update verfügbar", "%(n)d Updates verfügbar", home["updates"])
                % {"n": home["updates"]}
            )
        energy = home.get("energy")
        if energy:
            line = _("%(title)s: Bezug %(kwh)s kWh") % {
                "title": energy["title"],
                "kwh": energy["import_kwh"],
            }
            if energy["export_kwh"] is not None:
                line += ", " + _("Einspeisung %(kwh)s kWh") % {"kwh": energy["export_kwh"]}
            if energy["balance"] is not None:
                line += ", " + _("Saldo %(sum)s €") % {"sum": energy["balance"]}
            rows.append(f"{line}  {_link(energy['path'])}")
        section(_("Haus"), rows, more)
    section(
        _("Stand der Daten"),
        [
            f"{row['label']}: {row['message']}" + (f"  {_link(row['path'])}" if row["path"] else "")
            for row in content.get("freshness") or []
        ],
    )
    section(_("Jeeves selbst"), content["health"])
    lines.append(_("Im Dashboard: %(url)s") % {"url": _link(reverse("web:briefing"))})
    return "\n".join(lines).strip() + "\n"


def _claim(briefing: Briefing) -> bool:
    """Take the one mail of the day; whoever loses does nothing."""
    return bool(
        Briefing.objects.filter(pk=briefing.pk, mail_status=Briefing.Mail.NONE).update(
            mail_status=Briefing.Mail.SENDING
        )
    )


def _finish(briefing: Briefing, status: str, error: str = "", **fields) -> None:
    briefing.mail_status, briefing.mail_error = status, error[:100]
    for name, value in fields.items():
        setattr(briefing, name, value)
    briefing.save(update_fields=["mail_status", "mail_error", *fields])


def send(briefing: Briefing, *, client=None) -> str:
    """Mail the briefing to Christian himself, once. Returns the mail status."""
    if briefing.mail_status != Briefing.Mail.NONE or not _claim(briefing):
        briefing.refresh_from_db()
        return briefing.mail_status
    user = briefing.on_behalf_of
    mailbox = _mailbox()
    if mailbox is None:
        _finish(
            briefing, Briefing.Mail.OFF, "no_mailbox" if settings.JEEVES_BRIEFING_MAILBOX else ""
        )
        return briefing.mail_status
    to = recipient(mailbox)
    if not to:
        _finish(briefing, Briefing.Mail.OFF, "recipient_not_own")
        return briefing.mail_status
    if Autonomy.current().paused:
        _finish(briefing, Briefing.Mail.PAUSED)
        return briefing.mail_status
    title = subject(briefing.day)
    arguments = {
        "mailbox_urn": str(mailbox.urn),
        "to": to,
        "subject": title,
        "text": text(briefing.content),
    }
    # Stored before the call: the inbox copy must be recognised even if it arrives first.
    _finish(briefing, Briefing.Mail.SENDING, mail_subject=title, mail_from=mailbox.address)
    try:
        result = call_tool(mailbox.connection, TOOL, arguments, on_behalf_of=user, client=client)
    except ToolRefused as exc:
        error = f"refused_{exc.reason}"
    except McpError as exc:
        error = exc.error_type or "error"
    else:
        error = "tool_error" if result.is_error else ""
    if error:
        logger.warning("Briefing mail failed (%s)", error)
        _finish(briefing, Briefing.Mail.FAILED, error)
    else:
        _finish(briefing, Briefing.Mail.SENT, mailed_at=timezone.now())
    audit.record(
        action="orchestration.briefing_mailed",
        on_behalf_of=user,
        outcome=AuditEntry.Outcome.FAILED if error else AuditEntry.Outcome.OK,
        object_urn=briefing.urn,
        details={"mailbox_id": mailbox.pk, "error": error},
    )
    return briefing.mail_status


def is_own_mail(sender: str, subject_line: str) -> bool:
    """A briefing Jeeves mailed to Christian, arriving in a watched inbox: not to be triaged."""
    if not sender or not subject_line:
        return False
    since = timezone.localdate() - timedelta(days=OWN_MAIL_DAYS)
    return Briefing.objects.filter(
        day__gte=since, mail_from__iexact=sender, mail_subject=subject_line
    ).exists()


def run_briefing(*, client=None) -> Briefing:
    """One run of ``jeeves:briefing``: build today's briefing (once) and mail it (once)."""
    user = principal()
    briefing, _created = create(user)
    send(briefing, client=client)
    return briefing
