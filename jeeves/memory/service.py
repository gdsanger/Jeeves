"""The only way to write memory (ADR 0030).

- Facts: a run may *propose* facts; only a person confirms them in the app. A fact a person
  types in is confirmed at once. Only confirmed facts reach a prompt.
- Experience: condensed deterministically from the audit log (no model call), per skill.
- ``prompt_section`` is what skills see, in its own named section. Memory shapes judgement and
  tone; it never decides approvals or targets (``jeeves.rules`` and code do).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from .models import Experience, Fact

MAX_PROPOSALS_PER_RUN = 3
MAX_FACT_CHARS = 300


class MemoryError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _clean(text: str) -> str:
    return " ".join(str(text or "").split())[:MAX_FACT_CHARS]


def propose_facts(texts, *, run_urn: str, contexts=(), on_behalf_of) -> list[Fact]:
    """Store up to three suggestions of a run as proposals. Duplicates are skipped."""
    created = []
    for raw in list(texts or [])[:MAX_PROPOSALS_PER_RUN]:
        text = _clean(raw)
        if (
            not text
            or Fact.objects.filter(text__iexact=text).exclude(status=Fact.Status.RETIRED).exists()
        ):
            continue
        fact = Fact.objects.create(
            text=text,
            contexts=list(contexts),
            origin=Fact.Origin.SKILL,
            run_urn=str(run_urn),
            on_behalf_of=on_behalf_of,
        )
        audit.record(
            action="memory.fact_proposed",
            on_behalf_of=on_behalf_of,
            object_urn=fact.urn,
            contexts=fact.contexts,
            details={"run_urn": str(run_urn)},
        )
        created.append(fact)
    return created


def add_fact(text: str, *, by_user, contexts=()) -> Fact:
    text = _clean(text)
    if not text:
        raise MemoryError("Empty fact.", reason="empty")
    now = timezone.now()
    fact = Fact.objects.create(
        text=text,
        contexts=list(contexts),
        status=Fact.Status.CONFIRMED,
        origin=Fact.Origin.USER,
        on_behalf_of=by_user,
        decided_at=now,
        decided_by=by_user,
    )
    audit.record(
        action="memory.fact_added",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=fact.urn,
        contexts=fact.contexts,
    )
    return fact


_TRANSITIONS = {
    "confirm": ({Fact.Status.PROPOSED}, Fact.Status.CONFIRMED, "memory.fact_confirmed"),
    "reject": ({Fact.Status.PROPOSED}, Fact.Status.REJECTED, "memory.fact_rejected"),
    "retire": ({Fact.Status.CONFIRMED}, Fact.Status.RETIRED, "memory.fact_retired"),
}


def decide(fact: Fact, decision: str, *, by_user) -> Fact:
    """A person confirms, rejects or retires a fact. Only in the app."""
    allowed, new_status, action = _TRANSITIONS[decision]
    with transaction.atomic():
        fact = Fact.objects.select_for_update().get(pk=fact.pk)
        if fact.status not in allowed:
            raise MemoryError("Fact is not in a state for this.", reason="wrong_state")
        fact.status = new_status
        fact.decided_at = timezone.now()
        fact.decided_by = by_user
        fact.save(update_fields=["status", "decided_at", "decided_by"])
    audit.record(
        action=action,
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=fact.urn,
        contexts=fact.contexts,
    )
    return fact


def confirmed_facts(contexts=()) -> list[Fact]:
    """Confirmed facts without context labels plus those sharing a label with ``contexts``."""
    query = Q(contexts=[])
    for label in contexts or ():
        query |= Q(contexts__contains=[label])
    return list(
        Fact.objects.filter(query, status=Fact.Status.CONFIRMED).order_by("-decided_at")[
            : settings.JEEVES_MEMORY_MAX_FACTS_IN_PROMPT
        ]
    )


def _skill_name(value: str) -> str:
    return value.split("@", 1)[0]


def condense_experience(now=None) -> int:
    """Rebuild every skill's experience from the audit log of the last window. No model call;
    the same log always gives the same text."""
    now = now or timezone.now()
    days = settings.JEEVES_EXPERIENCE_WINDOW_DAYS
    entries = AuditEntry.objects.filter(
        created_at__gte=now - timedelta(days=days),
        action__in=[
            "skills.run_finished",
            "approvals.approved",
            "approvals.approved_by_rule",
            "approvals.rejected",
            "approvals.corrected",
            "approvals.expired",
        ],
    ).exclude(skill="")
    stats: dict[str, Counter] = defaultdict(Counter)
    corrected: dict[str, Counter] = defaultdict(Counter)
    for entry in entries.only("action", "skill", "outcome", "details").iterator():
        name = _skill_name(entry.skill)
        if entry.action == "skills.run_finished":
            stats[name]["runs"] += 1
            stats[name][f"runs_{entry.outcome}"] += 1
        else:
            stats[name][entry.action.split(".", 1)[1]] += 1
            if entry.action == "approvals.corrected":
                for arg in (entry.details or {}).get("arguments", []):
                    corrected[name][str(arg)] += 1
    for name, counter in stats.items():
        top = [arg for arg, _ in sorted(corrected[name].items(), key=lambda i: (-i[1], i[0]))][:3]
        Experience.objects.update_or_create(
            skill=name,
            defaults={
                "summary": _summary(counter, top, days),
                "stats": {**counter, "corrected_arguments": top},
                "window_days": days,
            },
        )
    Experience.objects.exclude(skill__in=list(stats)).delete()
    return len(stats)


def _summary(c: Counter, corrected_args: list[str], days: int) -> str:
    parts = [
        f"Letzte {days} Tage: {c['runs']} Läufe ({c['runs_ok']} ok, {c['runs_unclear']} unklar, "
        f"{c['runs_failed']} fehlgeschlagen)."
    ]
    decided = c["approved"] + c["approved_by_rule"] + c["rejected"] + c["expired"]
    if decided:
        parts.append(
            f"Vorschläge: {c['approved']} von Christian freigegeben, "
            f"{c['approved_by_rule']} per Regel, {c['rejected']} abgelehnt, "
            f"{c['expired']} verfallen."
        )
    if c["corrected"]:
        args = ", ".join(corrected_args)
        parts.append(f"{c['corrected']}× vor der Freigabe korrigiert, am häufigsten: {args}.")
    return " ".join(parts)


def prompt_section(skill: str, contexts=()) -> str:
    """The memory a skill sees: confirmed facts and its own experience, or ``""``."""
    facts = confirmed_facts(contexts)
    experience = Experience.objects.filter(skill=_skill_name(skill)).first()
    if not facts and experience is None:
        return ""
    lines = ["<memory>"]
    if facts:
        lines.append("Bestätigte Fakten:")
        lines += [f"- {fact.text}" for fact in facts]
    if experience is not None:
        lines.append(f"Erfahrung mit diesem Skill: {experience.summary}")
    lines.append("</memory>")
    return "\n".join(lines)
