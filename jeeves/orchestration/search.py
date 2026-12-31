"""The global search: one field, every area of the app (ADR 0095).

The search page under "Kontext" searches the index (mail, files, Outline). Christian's own
things live elsewhere: todos, matters, support cases, web researches and confirmed facts. The
global search asks each area once and lists the hits grouped by area, read only:

- **Context sources** through ``jeeves.context.search_sources`` (hybrid: keywords, literal and
  meaning, relevance by code, ADR 0064). Weak hits are only counted; the full list is one click
  away on the context page.
- **Matters** whose title or notes contain a term, and matters that hold one of the strong
  source hits ("enthält …"): a matter about the Allianz shows up although its title says
  "Kfz-Versicherung".
- **Todos, support cases, researches** whose text contains a term (``icontains``; these rows
  have no embeddings). Scored by PostgreSQL over every eligible row before the limit: a term
  in the title counts two, in any other field one, then the newest, then the highest pk.
- **Facts** through ``jeeves.memory.search_facts``: confirmed only, by term or by meaning.
- **People, organizations and projects** (ADR 0125) by name or identifier, shown with their
  context label. With a context picked, entities and matters of other contexts are left out.

What the query is about is decided by code (``jeeves.context.query.focus_terms``): question
and filler words are dropped for the word legs, the vector search takes the whole sentence.
Nothing here calls a model to answer; the answer in sentences is the Claude chat's role with
the Jeeves MCP connector. Nothing is written, nothing is audited (a search is no action).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Case, F, IntegerField, Q, Value, When
from django.utils import timezone

from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.context.models import Entity, Matter, MatterNote
from jeeves.context.query import focus_terms
from jeeves.memory import service as memory

from .models import SupportCase, Todo, WebResearch

SOURCES_SHOWN = 8
SNIPPET_CHARS = 160
MAX_QUERY_CHARS = 500


@dataclass(frozen=True)
class Hit:
    """One hit outside the index: the object, a snippet around the first term it contains and,
    for a matter found through a source, that source's title."""

    obj: object
    snippet: str = ""
    via: str = ""


@dataclass
class Result:
    query: str
    terms: list[str]
    sources: list = field(default_factory=list)
    weak_sources: int = 0
    matters: list[Hit] = field(default_factory=list)
    todos: list[Hit] = field(default_factory=list)
    support_cases: list[Hit] = field(default_factory=list)
    researches: list[Hit] = field(default_factory=list)
    facts: list = field(default_factory=list)
    entities: list[Hit] = field(default_factory=list)
    context: str = ""

    @property
    def total(self) -> int:
        return (
            len(self.sources)
            + len(self.matters)
            + len(self.todos)
            + len(self.support_cases)
            + len(self.researches)
            + len(self.facts)
            + len(self.entities)
        )


def snippet(text: str, terms: list[str], *, width: int = SNIPPET_CHARS) -> str:
    """A piece of ``text`` around the first term it contains, on one line; the start of the
    text if it contains none."""
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    folded = flat.casefold()
    positions = [folded.find(t) for t in terms if t and t in folded]
    if not positions:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(min(positions) - width // 3, 0)
    piece = flat[start : start + width]
    return ("…" if start else "") + piece + ("…" if start + width < len(flat) else "")


def _sum(expressions: list):
    """Sum of SQL expressions as a balanced tree: a long query never nests the expression
    (and so the compiler's recursion) deeper than log2(terms)."""
    while len(expressions) > 1:
        paired = [a + b for a, b in zip(expressions[::2], expressions[1::2], strict=False)]
        if len(expressions) % 2:
            paired.append(expressions[-1])
        expressions = paired
    return expressions[0]


def _ranked(
    qs, title: str, fields: list[str], terms: list[str], limit: int, *, recency: str
) -> list[Hit]:
    """Rows of ``qs`` whose ``title`` or ``fields`` contain a term, best first.

    PostgreSQL scores every eligible row before ``LIMIT``, so a newer weak match can never push
    an older strong one out: per term two points if it stands in the title, else one if it
    stands in any other field (the same term is never counted twice). Ties go to the newest
    ``recency`` value, then to the highest pk, so the order is stable. Terms only ever reach
    the query as ``icontains`` parameters (``%`` and ``_`` are escaped by Django)."""
    if not terms:
        return []
    per_term = []
    for term in terms:
        body = Q(**{f"{fields[0]}__icontains": term})
        for name in fields[1:]:
            body |= Q(**{f"{name}__icontains": term})
        per_term.append(
            Case(
                When(Q(**{f"{title}__icontains": term}), then=Value(2)),
                When(body, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
    rows = (
        qs.annotate(search_score=_sum(per_term))
        .filter(search_score__gt=0)
        .order_by(F("search_score").desc(), F(recency).desc(), "-pk")[:limit]
    )
    hits = []
    for row in rows:
        body = "\n".join(str(getattr(row, name) or "") for name in fields)
        hits.append(Hit(obj=row, snippet=snippet(body, terms)))
    return hits


def _matters(user, terms: list[str], source_hits, limit: int, context: str = "") -> list[Hit]:
    qs = Matter.objects.filter(on_behalf_of=user)
    if context:
        qs = qs.filter(contexts__contains=[context])
    hits = _ranked(qs, "title", ["notes"], terms, limit, recency="updated_at")
    seen = {hit.obj.pk for hit in hits}
    # A dated note (ADR 0147) leads to its matter.
    noted = MatterNote.objects.filter(matter__in=qs).select_related("matter")
    for note_hit in _ranked(noted, "text", ["text"], terms, limit, recency="occurred_at"):
        matter = note_hit.obj.matter
        if matter.pk not in seen and len(hits) < limit:
            seen.add(matter.pk)
            day = timezone.localdate(note_hit.obj.occurred_at)
            via = f"{note_hit.obj.get_kind_display()} {day:%d.%m.%Y}"
            hits.append(Hit(obj=matter, snippet=snippet(note_hit.obj.text, terms), via=via))
    for source_hit in source_hits:
        if len(hits) >= limit:
            break
        for matter in context_matters.matters_with(source_hit.source.urn).filter(on_behalf_of=user):
            if context and context not in (matter.contexts or []):
                continue
            if matter.pk in seen or len(hits) >= limit:
                continue
            seen.add(matter.pk)
            title = source_hit.source.title or source_hit.source.urn
            hits.append(Hit(obj=matter, snippet=snippet(matter.notes, terms), via=title))
    return hits


def _entities(user, terms: list[str], limit: int, context: str) -> list[Hit]:
    """Shown entities (not merged away) whose name, notes or an identifier contain a term."""
    if not terms:
        return []
    qs = Entity.objects.filter(on_behalf_of=user, merged_into__isnull=True)
    if context:
        qs = qs.filter(contexts__contains=[context])
    matching = Q()
    for term in terms:
        matching |= Q(identifiers__value__icontains=term)
    by_identifier = set(qs.filter(matching).values_list("pk", flat=True))
    hits = _ranked(qs, "name", ["notes"], terms, limit, recency="updated_at")
    seen = {hit.obj.pk for hit in hits}
    for entity in qs.filter(pk__in=by_identifier - seen).order_by("-updated_at")[
        : max(limit - len(hits), 0)
    ]:
        hits.append(Hit(obj=entity, snippet=snippet(entity.notes, terms)))
    return hits


def search(query: str, *, user, context_label: str = "") -> Result:
    """Search every area for ``query`` on behalf of ``user``; ``context_label`` keeps
    entities and matters of other contexts out."""
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    terms = focus_terms(query)
    label = " ".join((context_label or "").split()).lower()[:40]
    result = Result(query=query, terms=terms, context=label)
    if not query:
        return result
    per_area = settings.JEEVES_GLOBAL_SEARCH_PER_AREA
    hits = context.search_sources(query, limit=SOURCES_SHOWN * 2)
    strong = [hit for hit in hits if not hit.weak]
    result.sources = strong[:SOURCES_SHOWN]
    result.weak_sources = len(hits) - len(strong)
    result.matters = _matters(user, terms, result.sources, per_area, label)
    result.entities = _entities(user, terms, per_area, label)
    result.todos = _ranked(
        Todo.objects.filter(on_behalf_of=user),
        "title",
        ["text", "description"],
        terms,
        per_area,
        recency="created_at",
    )
    result.support_cases = _ranked(
        SupportCase.objects.filter(on_behalf_of=user),
        "issue_title",
        ["source_title", "request_text", "summary"],
        terms,
        per_area,
        recency="created_at",
    )
    result.researches = _ranked(
        WebResearch.objects.filter(on_behalf_of=user),
        "title",
        ["question", "answer"],
        terms,
        per_area,
        recency="created_at",
    )
    result.facts = memory.search_facts(query, terms, on_behalf_of=user, limit=per_area)
    return result
