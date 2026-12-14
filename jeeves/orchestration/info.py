"""The "Info" list: mails sorted as information, to look over and tick off (ADR 0062).

The mail butler routes issues, invoices and requests; a mail the triage sorts as ``info`` gets
no routing step, only its Outlook label. Some of these still matter (a filter reports air in its
pump chamber), so the dashboard lists them:

- **Built from the triage, read only.** An item is the latest successful triage run of a mail
  from the last ``JEEVES_INFO_DAYS`` days whose kind is ``info`` or ``support`` (a request:
  the butler no longer hands it to KiGis as a task, ADR 0066; its suggested step is the
  hint). Nothing is copied: summary, suggested step and the possible need for action
  (``action_hint``) come from the run's result.
  A mail a person already handled another way ("Falsch eingeordnet?", ADR 0060) drops out.
- **Not "Braucht dich".** Info never counts as a case that needs the person; it is a list to
  look over, not a queue that blocks.
- **The only state is the acknowledgement** (``InfoAcknowledgement``): taken note of, or taken
  note of with a follow-up. A follow-up is started by the person's click only:
  - a todo, through ``todos.capture`` with a text code prefills from the mail and the person
    edits (qualification and hand-overs follow as for every todo);
  - another skill on the mail, through ``reclassify.reclassify`` on the mail's own proposal
    (an Agira issue, a KiGis task, a reply, the upload skills per attachment), with normal
    approval.
- **A possible need for action is a hint, never a todo.** The triage may fill ``action_hint``;
  the list shows it and offers "Aufgabe anlegen?". No code creates a todo by itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit import service as audit
from jeeves.connections.models import MailMessage
from jeeves.core.urn import URN, InvalidURN
from jeeves.skills.models import SkillRun

from . import reclassify, todos
from .models import InfoAcknowledgement, Task
from .service import OfferError

INFO_KIND = "info"
# Requests are listed too: Christian decides here whether one becomes a todo (ADR 0066).
REQUEST_KIND = "support"
LISTED_KINDS = (INFO_KIND, REQUEST_KIND)
HINT_MAX = 300
# Upper bound of triage runs read for one list; far above a fortnight of mail.
RUNS_READ = 1000
DASHBOARD_SHOWN = 5


@dataclass
class InfoItem:
    mail: MailMessage
    run: SkillRun
    summary: str
    suggested_step: str
    hint: str
    kind: str = INFO_KIND
    proposal: Proposal | None = None
    acknowledgement: InfoAcknowledgement | None = None
    corrected: bool = False
    options: list = field(default_factory=list)

    @property
    def mail_urn(self) -> str:
        return str(self.mail.urn)

    @property
    def received_at(self):
        return self.mail.received_at or self.mail.created_at


def _text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _mail_pk(urn: str) -> int | None:
    try:
        parsed = URN.parse(str(urn))
    except InvalidURN:
        return None
    if (parsed.system, parsed.type) != ("jeeves", "mail") or not parsed.id.isdigit():
        return None
    return int(parsed.id)


def _since():
    return timezone.now() - timedelta(days=settings.JEEVES_INFO_DAYS)


def _latest_triage(user, mail_urns: list[str] | None = None) -> dict[str, SkillRun]:
    """The latest successful triage run per mail, newest mail first."""
    runs = SkillRun.objects.filter(
        skill=settings.JEEVES_INFO_TRIAGE_SKILL, status=SkillRun.Status.OK, on_behalf_of=user
    )
    if mail_urns is None:
        runs = runs.filter(started_at__gte=_since())
    else:
        runs = runs.filter(inputs__mail_urn__in=mail_urns)
    latest: dict[str, SkillRun] = {}
    for run in runs.order_by("-started_at", "-pk")[:RUNS_READ]:
        urn = str((run.inputs or {}).get("mail_urn", ""))
        if urn and urn not in latest:
            latest[urn] = run
    return latest


def _proposals(mail_urns: list[str]) -> dict[str, Proposal]:
    """The proposal of the mail's latest ``mark-mail`` run: the "info" card in the inbox, and
    the proposal "Falsch eingeordnet?" works on."""
    runs = SkillRun.objects.filter(
        skill=reclassify.MARK_SKILL, inputs__mail_urn__in=mail_urns
    ).order_by("-started_at", "-pk")
    run_urns: dict[str, str] = {}
    for run in runs:
        run_urns.setdefault(str(run.inputs.get("mail_urn")), str(run.urn))
    by_run = {p.run_urn: p for p in Proposal.objects.filter(run_urn__in=list(run_urns.values()))}
    return {mail: by_run[run] for mail, run in run_urns.items() if run in by_run}


def _corrected(user, mail_urns: list[str]) -> set[str]:
    """Mails a person already handled another way (ADR 0060): not info any more."""
    return set(
        Task.objects.filter(
            kind=Task.Kind.SKILL,
            origin=Task.Origin.USER,
            origin_urn__in=mail_urns,
            on_behalf_of=user,
        )
        .exclude(name=reclassify.MARK_SKILL)
        .values_list("origin_urn", flat=True)
    )


def _items(user, latest: dict[str, SkillRun]) -> list[InfoItem]:
    runs = {
        urn: run
        for urn, run in latest.items()
        if isinstance(run.result, dict) and run.result.get("kind") in LISTED_KINDS
    }
    pks = {urn: _mail_pk(urn) for urn in runs}
    mails = MailMessage.objects.select_related("mailbox").in_bulk(
        [pk for pk in pks.values() if pk is not None]
    )
    urns = [urn for urn, pk in pks.items() if pk in mails]
    proposals = _proposals(urns)
    acks = {
        a.mail_urn: a
        for a in InfoAcknowledgement.objects.filter(on_behalf_of=user, mail_urn__in=urns)
    }
    corrected = _corrected(user, urns)
    items = []
    for urn in urns:
        result = runs[urn].result
        kind = result.get("kind")
        hint = _text(result.get("action_hint"), HINT_MAX)
        if kind == REQUEST_KIND and not hint:
            # A request always asks something of Christian; its next step is the hint.
            hint = _text(result.get("suggested_step"), HINT_MAX)
        items.append(
            InfoItem(
                mail=mails[pks[urn]],
                run=runs[urn],
                summary=_text(result.get("summary"), 600),
                suggested_step=_text(result.get("suggested_step"), HINT_MAX),
                hint=hint,
                kind=kind,
                proposal=proposals.get(urn),
                acknowledgement=acks.get(urn),
                corrected=urn in corrected,
            )
        )
    return items


def open_items(user) -> list[InfoItem]:
    """Info mails not yet taken note of: those with a possible need for action first, then the
    newest."""
    items = [
        i
        for i in _items(user, _latest_triage(user))
        if i.acknowledgement is None and not i.corrected
    ]
    items.sort(key=lambda i: (not i.hint, -i.received_at.timestamp()))
    return items


def recently_acknowledged(user, limit: int = 15) -> list[InfoItem]:
    acks = list(InfoAcknowledgement.objects.filter(on_behalf_of=user)[:limit])
    items = {i.mail_urn: i for i in _items(user, _latest_triage(user, [a.mail_urn for a in acks]))}
    return [items[a.mail_urn] for a in acks if a.mail_urn in items]


def board(user) -> dict:
    """The dashboard card: a few open items and the count."""
    items = open_items(user)
    return {
        "items": items[:DASHBOARD_SHOWN],
        "count": len(items),
        "hints": sum(bool(i.hint) for i in items),
        "days": settings.JEEVES_INFO_DAYS,
    }


def get(user, mail_pk: int) -> InfoItem | None:
    """One info item of the person, open or taken note of, with its follow-up options."""
    mail = MailMessage.objects.filter(pk=mail_pk).first()
    if mail is None:
        return None
    items = _items(user, _latest_triage(user, [str(mail.urn)]))
    if not items:
        return None
    item = items[0]
    item.options = reclassify.options(item.proposal) if item.proposal else []
    return item


def suggested_fact(item: InfoItem) -> str:
    """The sentence "Falsch eingeordnet?" prefills for the memory (ADR 0060)."""
    return reclassify.suggested_fact(item.proposal) if item.proposal else ""


def todo_text(item: InfoItem) -> str:
    """The todo code suggests for an info mail; the person edits it before capturing."""
    first = item.hint or item.suggested_step or item.mail.subject or str(item.mail_urn)
    origin = f"Aus der Mail „{_text(item.mail.subject, 200)}“"
    if item.mail.sender:
        origin += f" von {item.mail.sender}"
    return f"{first}\n\n{origin} ({item.mail_urn})."


def _record(action: str, item: InfoItem, by_user, **details) -> None:
    audit.record(
        action=action,
        on_behalf_of=by_user,
        actor_user=by_user,
        object_urn=item.mail_urn,
        skill=settings.JEEVES_INFO_TRIAGE_SKILL,
        contexts=list(item.run.contexts or []),
        details={"run": str(item.run.urn), **details},
    )


def acknowledge(
    item: InfoItem,
    *,
    by_user,
    outcome: str = InfoAcknowledgement.Outcome.SEEN,
    follow_up_urn: str = "",
) -> InfoAcknowledgement:
    """Take note of the mail. A later follow-up refines an earlier "seen"."""
    with transaction.atomic():
        ack = (
            InfoAcknowledgement.objects.select_for_update()
            .filter(on_behalf_of=by_user, mail_urn=item.mail_urn)
            .first()
        )
        if ack is None:
            try:
                with transaction.atomic():
                    ack = InfoAcknowledgement.objects.create(
                        on_behalf_of=by_user,
                        mail_urn=item.mail_urn,
                        outcome=outcome,
                        follow_up_urn=follow_up_urn,
                    )
            except IntegrityError:
                # A second click at the same moment: the first one counts.
                return InfoAcknowledgement.objects.get(on_behalf_of=by_user, mail_urn=item.mail_urn)
        elif outcome != InfoAcknowledgement.Outcome.SEEN:
            ack.outcome = outcome
            ack.follow_up_urn = follow_up_urn
            ack.save(update_fields=["outcome", "follow_up_urn"])
        else:
            return ack
        _record(
            "orchestration.info_acknowledged",
            item,
            by_user,
            outcome=str(outcome),
            follow_up=follow_up_urn,
        )
    item.acknowledgement = ack
    return ack


def acknowledge_all(user) -> int:
    """Take note of every open item at once (no follow-ups)."""
    items = open_items(user)
    for item in items:
        acknowledge(item, by_user=user)
    return len(items)


def reopen(item: InfoItem, *, by_user) -> None:
    """Put the mail back on the list. A follow-up it started stays."""
    with transaction.atomic():
        deleted, _ = InfoAcknowledgement.objects.filter(
            on_behalf_of=by_user, mail_urn=item.mail_urn
        ).delete()
        if deleted:
            _record("orchestration.info_reopened", item, by_user)
    item.acknowledgement = None


def create_todo(item: InfoItem, text: str, *, by_user):
    """Capture the person's text as a todo and take note of the mail."""
    with transaction.atomic():
        todo = todos.capture(text, by_user=by_user)
        acknowledge(
            item,
            by_user=by_user,
            outcome=InfoAcknowledgement.Outcome.TODO,
            follow_up_urn=str(todo.urn),
        )
    return todo


def follow_up(item: InfoItem, key: str, *, by_user, remember: str = "") -> reclassify.Outcome:
    """Run another skill on the mail ("Falsch eingeordnet?", ADR 0060) and take note of it.
    ``remember`` is the person's sentence for the future, kept as a confirmed fact."""
    if item.proposal is None:
        raise OfferError("Das lässt sich hier nicht wählen.", reason="not_offered")
    with transaction.atomic():
        outcome = reclassify.reclassify(item.proposal, key, by_user=by_user, remember=remember)
        acknowledge(
            item,
            by_user=by_user,
            outcome=InfoAcknowledgement.Outcome.RECLASSIFIED,
            follow_up_urn=str(outcome.task.urn),
        )
    return outcome
