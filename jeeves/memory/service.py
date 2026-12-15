"""The only way to write memory (ADR 0030).

- Facts: a run may *propose* facts; only a person confirms them in the app. A fact a person
  types in is confirmed at once. Only confirmed facts reach a prompt.
- Before a proposal is stored it is compared with the known facts (ADR 0050): a fact like a
  rejected or confirmed one is skipped, a richer version of a pending proposal replaces its
  text, a richer version of a confirmed fact becomes a proposal that retires the older fact
  once confirmed. Facts about newsletters and marketing mail are never proposed. Nothing is
  deleted; a confirmed fact changes only by a person's click.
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
from pgvector.django import CosineDistance

from jeeves.ai import gateway
from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry

from . import similarity
from .models import Experience, Fact

MAX_PROPOSALS_PER_RUN = 3
MAX_FACT_CHARS = 300
EMBED_BATCH = 8
# Facts a new proposal is compared with. Retired facts no longer hold and may come back.
_KNOWN = (Fact.Status.PROPOSED, Fact.Status.CONFIRMED, Fact.Status.REJECTED)


class MemoryError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _clean(text: str) -> str:
    return " ".join(str(text or "").split())[:MAX_FACT_CHARS]


def _embed(texts: list[str], *, run_urn=None) -> list | None:
    """Vectors for ``texts``, or ``None`` if the gateway refuses or the host is down."""
    if not texts:
        return []
    choice = gateway.ModelChoice("embeddings", settings.JEEVES_EMBEDDINGS_MODEL)
    try:
        result = gateway.embed(choice, texts, skill="memory", run_urn=run_urn)
    except gateway.GatewayError:
        return None
    return result.vectors if len(result.vectors) == len(texts) else None


def _vector(fact: Fact):
    if fact.embedding is None or fact.embedding_model != settings.JEEVES_EMBEDDINGS_MODEL:
        return None
    return fact.embedding


def similarity_of(text: str, vector, fact: Fact) -> float:
    """How alike a text (with its vector, if any) and a stored fact are, 0..1."""
    score = similarity.word_similarity(text, fact.text)
    if score >= settings.JEEVES_MEMORY_SIMILAR_WORDS:
        return score
    cosine = similarity.cosine(vector, _vector(fact))
    if cosine >= settings.JEEVES_MEMORY_SIMILAR_COSINE:
        return cosine
    return 0.0


def most_similar(text: str, vector, facts) -> tuple[Fact, float] | None:
    best = None
    for fact in facts:
        score = similarity_of(text, vector, fact)
        if score and (best is None or score > best[1]):
            best = (fact, score)
    return best


def _richer(new: str, old: str) -> bool:
    return similarity.richness(new) > similarity.richness(old)


def _skipped(text_reason: str, *, run_urn, on_behalf_of, contexts, similar: Fact | None = None):
    details = {"run_urn": str(run_urn), "reason": text_reason}
    if similar is not None:
        details["similar_to"] = str(similar.urn)
    audit.record(
        action="memory.fact_skipped",
        on_behalf_of=on_behalf_of,
        contexts=list(contexts),
        details=details,
    )


def propose_facts(texts, *, run_urn: str, contexts=(), on_behalf_of) -> list[Fact]:
    """Store up to three suggestions of a run as proposals (ADR 0030, 0050).

    Returns the proposals created or enriched. Similar facts are skipped or merged, facts about
    newsletters and marketing mail are refused; each such case is audited.
    """
    candidates = []
    for raw in list(texts or [])[:MAX_PROPOSALS_PER_RUN]:
        text = _clean(raw)
        if not text:
            continue
        if similarity.low_value_reason(text):
            _skipped("low_value", run_urn=run_urn, on_behalf_of=on_behalf_of, contexts=contexts)
            continue
        candidates.append(text)
    if not candidates:
        return []
    vectors = _embed(candidates, run_urn=run_urn) or [None] * len(candidates)
    model = settings.JEEVES_EMBEDDINGS_MODEL
    known = list(Fact.objects.filter(status__in=_KNOWN))
    changed = []
    for text, vector in zip(candidates, vectors, strict=True):
        match = most_similar(text, vector, known)
        embedding = {"embedding": vector, "embedding_model": model if vector is not None else ""}
        if match is None:
            fact = _create_proposal(text, embedding, run_urn, contexts, on_behalf_of)
            known.append(fact)
            changed.append(fact)
            continue
        similar, _score = match
        if not _richer(text, similar.text) or similar.status == Fact.Status.REJECTED:
            _skipped(
                "duplicate",
                run_urn=run_urn,
                on_behalf_of=on_behalf_of,
                contexts=contexts,
                similar=similar,
            )
            continue
        if similar.status == Fact.Status.PROPOSED:
            similar.text = text
            similar.contexts = sorted(set(similar.contexts) | set(contexts))
            similar.embedding = embedding["embedding"]
            similar.embedding_model = embedding["embedding_model"]
            similar.save(update_fields=["text", "contexts", "embedding", "embedding_model"])
            audit.record(
                action="memory.fact_merged",
                on_behalf_of=on_behalf_of,
                object_urn=similar.urn,
                contexts=similar.contexts,
                details={"run_urn": str(run_urn)},
            )
            changed.append(similar)
            continue
        # A richer version of a confirmed fact: a person decides whether it replaces it.
        fact = _create_proposal(
            text, embedding, run_urn, contexts, on_behalf_of, supersedes=similar
        )
        known.append(fact)
        changed.append(fact)
    return changed


def _create_proposal(text, embedding, run_urn, contexts, on_behalf_of, supersedes=None) -> Fact:
    fact = Fact.objects.create(
        text=text,
        contexts=list(contexts),
        origin=Fact.Origin.SKILL,
        run_urn=str(run_urn),
        on_behalf_of=on_behalf_of,
        supersedes=supersedes,
        **embedding,
    )
    details = {"run_urn": str(run_urn)}
    if supersedes is not None:
        details["supersedes"] = str(supersedes.urn)
    audit.record(
        action="memory.fact_proposed",
        on_behalf_of=on_behalf_of,
        object_urn=fact.urn,
        contexts=fact.contexts,
        details=details,
    )
    return fact


def embed_pending_facts() -> int:
    """Embed one batch of known facts that have no vector of the current model yet.

    For the comparison only; fits the short cluster timeout (one HTTP call). Returns how
    many facts got a vector.
    """
    model = settings.JEEVES_EMBEDDINGS_MODEL
    facts = list(
        Fact.objects.filter(status__in=(Fact.Status.PROPOSED, Fact.Status.CONFIRMED))
        .filter(Q(embedding__isnull=True) | ~Q(embedding_model=model))
        .order_by("pk")[:EMBED_BATCH]
    )
    vectors = _embed([fact.text for fact in facts])
    if not vectors:
        return 0
    for fact, vector in zip(facts, vectors, strict=True):
        fact.embedding, fact.embedding_model = vector, model
        fact.save(update_fields=["embedding", "embedding_model"])
    return len(facts)


def similar_facts() -> dict[int, list[Fact]]:
    """For the memory page: per pending or confirmed fact, the others that look alike.

    Uses stored vectors and words only; a page view never calls a model. A hint for the
    person, who retires what is outdated. Nothing is deleted or merged here.
    """
    facts = list(Fact.objects.filter(status__in=(Fact.Status.PROPOSED, Fact.Status.CONFIRMED)))
    result: dict[int, list[Fact]] = {}
    for i, fact in enumerate(facts):
        for other in facts[i + 1 :]:
            if similarity_of(fact.text, _vector(fact), other):
                result.setdefault(fact.pk, []).append(other)
                result.setdefault(other.pk, []).append(fact)
    return result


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
        retired = None
        if new_status == Fact.Status.CONFIRMED and fact.supersedes_id:
            retired = (
                Fact.objects.select_for_update()
                .filter(pk=fact.supersedes_id, status=Fact.Status.CONFIRMED)
                .first()
            )
            if retired is not None:
                retired.status = Fact.Status.RETIRED
                retired.decided_at = fact.decided_at
                retired.decided_by = by_user
                retired.save(update_fields=["status", "decided_at", "decided_by"])
    audit.record(
        action=action,
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=fact.urn,
        contexts=fact.contexts,
    )
    if retired is not None:
        audit.record(
            action="memory.fact_retired",
            actor_user=by_user,
            on_behalf_of=by_user,
            object_urn=retired.urn,
            contexts=retired.contexts,
            details={"superseded_by": str(fact.urn)},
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


def search_facts(query: str, terms: list[str], *, on_behalf_of, limit: int = 5) -> list[Fact]:
    """Confirmed facts for the global search (ADR 0095), read only: a fact that contains one of
    ``terms`` (the words the query is about) or is close in meaning to the whole ``query``
    (cosine at least ``JEEVES_GLOBAL_SEARCH_FACT_SIMILARITY``). Facts with more terms first,
    then the closer ones. Without embeddings (host down) only the words count."""
    facts = Fact.objects.filter(status=Fact.Status.CONFIRMED, on_behalf_of=on_behalf_of)
    words = [t for t in terms if t]
    scored: dict[int, tuple[int, float, Fact]] = {}
    if words:
        condition = Q()
        for word in words:
            condition |= Q(text__icontains=word)
        for fact in facts.filter(condition)[: limit * 4]:
            text = fact.text.casefold()
            scored[fact.pk] = (sum(1 for w in words if w in text), 0.0, fact)
    vectors = _embed([query]) if (query or "").strip() else None
    if vectors:
        close = (
            facts.filter(embedding__isnull=False, embedding_model=settings.JEEVES_EMBEDDINGS_MODEL)
            .annotate(distance=CosineDistance("embedding", vectors[0]))
            .order_by("distance")[: limit * 2]
        )
        for fact in close:
            cosine = 1 - float(fact.distance)
            if cosine < settings.JEEVES_GLOBAL_SEARCH_FACT_SIMILARITY:
                continue
            count = scored.get(fact.pk, (0, 0.0, fact))[0]
            scored[fact.pk] = (count, cosine, fact)
    ranked = sorted(scored.values(), key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [fact for _, _, fact in ranked[:limit]]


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
