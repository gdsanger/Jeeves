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
  have no embeddings). More terms first, a term in the title counts double, then the newest.
- **Facts** through ``jeeves.memory.search_facts``: confirmed only, by term or by meaning.

What the query is about is decided by code (``jeeves.context.query.focus_terms``): question
and filler words are dropped for the word legs, the vector search takes the whole sentence.
Nothing here calls a model to answer; the answer in sentences is the Claude chat's role with
the Jeeves MCP connector. Nothing is written, nothing is audited (a search is no action).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.conf import settings
from django.db.models import Q

from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.context.models import Matter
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

    @property
    def total(self) -> int:
        return (
            len(self.sources)
            + len(self.matters)
            + len(self.todos)
            + len(self.support_cases)
            + len(self.researches)
            + len(self.facts)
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


def _ranked(qs, title: str, fields: list[str], terms: list[str], limit: int) -> list[Hit]:
    """Rows of ``qs`` whose ``title`` or ``fields`` contain a term, best first: a term in the
    title counts two, elsewhere one; ties go to the newest (the queryset's order)."""
    if not terms:
        return []
    condition = Q()
    for term in terms:
        for name in [title, *fields]:
            condition |= Q(**{f"{name}__icontains": term})
    scored = []
    for position, row in enumerate(qs.filter(condition)[: limit * 6]):
        head = str(getattr(row, title) or "").casefold()
        body = "\n".join(str(getattr(row, name) or "") for name in fields)
        folded = body.casefold()
        score = sum(2 if t in head else 1 if t in folded else 0 for t in terms)
        scored.append((score, -position, row, body))
    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [Hit(obj=row, snippet=snippet(body, terms)) for _, _, row, body in scored[:limit]]


def _matters(user, terms: list[str], source_hits, limit: int) -> list[Hit]:
    qs = Matter.objects.filter(on_behalf_of=user).order_by("-updated_at")
    hits = _ranked(qs, "title", ["notes"], terms, limit)
    seen = {hit.obj.pk for hit in hits}
    for source_hit in source_hits:
        if len(hits) >= limit:
            break
        for matter in context_matters.matters_with(source_hit.source.urn).filter(on_behalf_of=user):
            if matter.pk in seen or len(hits) >= limit:
                continue
            seen.add(matter.pk)
            title = source_hit.source.title or source_hit.source.urn
            hits.append(Hit(obj=matter, snippet=snippet(matter.notes, terms), via=title))
    return hits


def search(query: str, *, user) -> Result:
    """Search every area for ``query`` on behalf of ``user``."""
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    terms = focus_terms(query)
    result = Result(query=query, terms=terms)
    if not query:
        return result
    per_area = settings.JEEVES_GLOBAL_SEARCH_PER_AREA
    hits = context.search_sources(query, limit=SOURCES_SHOWN * 2)
    strong = [hit for hit in hits if not hit.weak]
    result.sources = strong[:SOURCES_SHOWN]
    result.weak_sources = len(hits) - len(strong)
    result.matters = _matters(user, terms, result.sources, per_area)
    result.todos = _ranked(
        Todo.objects.filter(on_behalf_of=user).order_by("-created_at"),
        "title",
        ["text", "description"],
        terms,
        per_area,
    )
    result.support_cases = _ranked(
        SupportCase.objects.filter(on_behalf_of=user).order_by("-created_at"),
        "issue_title",
        ["source_title", "request_text", "summary"],
        terms,
        per_area,
    )
    result.researches = _ranked(
        WebResearch.objects.filter(on_behalf_of=user).order_by("-created_at"),
        "title",
        ["question", "answer"],
        terms,
        per_area,
    )
    result.facts = memory.search_facts(query, terms, on_behalf_of=user, limit=per_area)
    return result
