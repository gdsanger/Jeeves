"""Keep advertising, spam and routine notices out of the context (ADR 0072).

Every mail is indexed when it arrives (ADR 0034), before anyone knows what it is. The mail
triage then sorts it; code reads that result and hides from the context what carries nothing
worth finding later:

- ``newsletter`` (advertising only) and ``spam``;
- ``info`` the triage marks as ``routine``: an automatic notice without lasting value (a mined
  block, a token about to expire, a generic promotion of a platform).

Anything else stays, and so does a mail whose triage says nothing about it (older runs, an
unclear triage): when in doubt, the mail stays findable. Security advisories, monitoring
alerts and account notices are ``info`` without ``routine``.

Hiding is ``jeeves.context.exclude``: embeddings go, no search returns the mail, its text stays
readable by URN for the butler's later steps and for "Falsch eingeordnet?". The mailbox is
never touched; binning stays the job of ``trash-mail`` with its approval. A person's "keep it"
(``context.keep``, also implied by "Falsch eingeordnet?") wins for good. Attachments are not
hidden: a stored file is shared by every mail that carried it.
"""

from __future__ import annotations

import logging

from django.conf import settings

from jeeves.audit import service as audit
from jeeves.context import service as context
from jeeves.context.models import Source
from jeeves.skills.models import SkillRun

from .models import Task

log = logging.getLogger(__name__)

KINDS = {
    "newsletter": Source.Exclusion.NEWSLETTER,
    "spam": Source.Exclusion.SPAM,
}
ROUTINE_KIND = "info"
MARK_SKILL = "mark-mail"


def exclusion_of(result) -> str:
    """Why a triage result keeps its mail out of the context; empty if it stays."""
    if not isinstance(result, dict):
        return ""
    kind = result.get("kind")
    if kind in KINDS:
        return KINDS[kind]
    if kind == ROUTINE_KIND and result.get("routine") is True:
        return Source.Exclusion.ROUTINE
    return ""


def _latest(runs) -> dict[str, SkillRun]:
    latest: dict[str, SkillRun] = {}
    for run in runs.order_by("-started_at", "-pk"):
        urn = str((run.inputs or {}).get("mail_urn", ""))
        if urn and urn not in latest:
            latest[urn] = run
    return latest


def _corrected(mail_urns: list[str]) -> set[str]:
    """Mails a person handled another way ("Falsch eingeordnet?", ADR 0060)."""
    return set(
        Task.objects.filter(kind=Task.Kind.SKILL, origin=Task.Origin.USER, origin_urn__in=mail_urns)
        .exclude(name=MARK_SKILL)
        .values_list("origin_urn", flat=True)
    )


def sweep(*, task_urn: str | None = None) -> int:
    """Hide the mails whose latest successful triage says so; returns how many were hidden.

    With ``task_urn`` only the triage of that task (the mail butler, after each step);
    without, every mail Jeeves has triaged (the backlog, ``exclude_noise``)."""
    runs = SkillRun.objects.filter(
        skill=settings.JEEVES_INFO_TRIAGE_SKILL, status=SkillRun.Status.OK
    )
    if task_urn is not None:
        runs = runs.filter(task_urn=task_urn)
    latest = {urn: run for urn, run in _latest(runs).items() if exclusion_of(run.result)}
    if not latest:
        return 0
    corrected = _corrected(list(latest))
    hidden = 0
    for urn, run in latest.items():
        if urn in corrected:
            continue
        reason = exclusion_of(run.result)
        source = context.exclude(urn, reason=reason)
        if source is None:
            continue
        hidden += 1
        audit.record(
            action="context.source_excluded",
            on_behalf_of=run.on_behalf_of,
            object_urn=urn,
            skill=run.skill,
            contexts=source.contexts or [],
            details={"reason": reason, "run": str(run.urn)},
        )
    return hidden


def keep(urn: str, *, by_user) -> bool:
    """A person keeps a mail in the context; ``True`` if a hidden one came back."""
    back = context.keep(urn)
    if back:
        audit.record(
            action="context.source_kept",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=urn,
        )
    return back
