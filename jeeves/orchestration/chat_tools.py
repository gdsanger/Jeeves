"""The chat's tools (ADR 0146): a list fixed in code, all of them read only.

A tool returns its result for the model and the things it named (``refs``: URN to label and app
path), so the reply can link only to what code returned. Everything is read for the person the
conversation belongs to.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from django.urls import reverse

from jeeves.approvals.models import Proposal
from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN

from . import matters, todos
from . import search as global_search
from .models import Task

SOURCE_CHARS = 8_000
ARGUMENT_MAX = 500
ROWS = 30


@dataclass
class Outcome:
    result: object
    refs: dict[str, dict] = field(default_factory=dict)

    def ref(self, urn, label: str, path: str) -> str:
        self.refs[str(urn)] = {"label": str(label)[:120], "path": path}
        return str(urn)


@dataclass(frozen=True)
class Tool:
    description: str
    run: Callable


def _source_path(urn: str) -> str:
    return reverse("web:source", args=[urn])


def _search(user, argument: str) -> Outcome:
    out = Outcome({})
    if not argument:
        out.result = {"error": "Give a search term or a question in 'argument'."}
        return out
    found = global_search.search(argument, user=user)

    def rows(hits, path, label):
        return [
            {
                "urn": out.ref(h.obj.urn, label(h.obj), reverse(path, args=[h.obj.pk])),
                "title": label(h.obj),
                "snippet": h.snippet,
            }
            for h in hits
        ]

    out.result = {
        "sources": [
            {
                "urn": out.ref(
                    h.source.urn, h.source.title or h.source.urn, _source_path(h.source.urn)
                ),
                "title": h.source.title,
                "kind": h.source.kind,
                "passage": h.passages[0] if h.passages else "",
            }
            for h in found.sources
        ],
        "todos": rows(found.todos, "web:todo", lambda t: t.title),
        "matters": rows(found.matters, "web:matter", lambda m: m.title),
        "support_cases": rows(found.support_cases, "web:support_case", lambda c: c.title),
        "researches": rows(found.researches, "web:research", lambda r: r.display_title),
        "facts": [f.text for f in found.facts],
    }
    return out


def _read_source(user, argument: str) -> Outcome:
    out = Outcome({})
    text = context.text_for(argument, max_chars=SOURCE_CHARS) if argument else ""
    if not text:
        out.result = {"error": "Unknown source or no text. Take the URN from a search result."}
        return out
    title = context.title_for(argument) or argument
    out.ref(argument, title, _source_path(argument))
    out.result = {"urn": argument, "title": title, "text": text}
    return out


def _list_todos(user, argument: str) -> Outcome:
    out = Outcome({})
    out.result = [
        {
            "urn": out.ref(t.urn, t.title, reverse("web:todo", args=[t.pk])),
            "number": t.pk,
            "title": t.title,
            "priority": t.priority,
            "due_on": t.due_on,
            "follow_up_on": t.follow_up_on,
        }
        for t in (entry["todo"] for entry in todos.open_todos(user)[:ROWS])
    ]
    return out


def _list_matters(user, argument: str) -> Outcome:
    out = Outcome({})
    out.result = [
        {
            "urn": out.ref(
                row["matter"].urn,
                row["matter"].title,
                reverse("web:matter", args=[row["matter"].pk]),
            ),
            "title": row["matter"].title,
            "status": row["matter"].status,
            "items": row["count"],
        }
        for row in matters.overview(user)[:ROWS]
    ]
    return out


def _matter_of(user, argument: str):
    try:
        urn = URN.parse(argument)
    except InvalidURN:
        return None
    if urn.system != "jeeves" or urn.type != "matter" or not urn.id.isdigit():
        return None
    return matters.get(int(urn.id), user)


def _get_matter(user, argument: str) -> Outcome:
    out = Outcome({})
    matter = _matter_of(user, argument)
    if matter is None:
        out.result = {"error": "Unknown matter. Take the URN from list_matters or a search."}
        return out
    stand = matters.latest_summary(matter, matters.results(matter))
    out.ref(matter.urn, matter.title, reverse("web:matter", args=[matter.pk]))
    items = []
    for row in matters.rows(matter)[:ROWS]:
        urn = row["item"].urn
        if context_matters.kind_of(urn) in ("mail", "upload", "outline"):
            out.ref(urn, row["info"].title, _source_path(urn))
        items.append({"urn": urn, "title": row["info"].title, "date": row["at"]})
    out.result = {
        "urn": str(matter.urn),
        "title": matter.title,
        "status": matter.status,
        "notes": matter.notes,
        "items": items,
        "summary": stand["summary"] if stand else "",
    }
    return out


def _list_proposals(user, argument: str) -> Outcome:
    out = Outcome({})
    out.result = [
        {
            "urn": out.ref(p.urn, p.title, reverse("web:proposal", args=[p.pk])),
            "title": p.title,
            "status": p.status,
            "created_at": p.created_at,
        }
        for p in Proposal.objects.filter(on_behalf_of=user, status__in=Proposal.OPEN).order_by(
            "-created_at", "-pk"
        )[:ROWS]
    ]
    return out


def _list_tasks(user, argument: str) -> Outcome:
    """What Jeeves is doing or did last; the chat's own replies are left out."""
    tasks = Task.objects.filter(on_behalf_of=user).exclude(kind=Task.Kind.CHAT)
    return Outcome(
        [
            {
                "urn": str(t.urn),
                "kind": t.kind,
                "name": t.name,
                "status": t.status,
                "result": t.result_status,
                "error": t.error_type,
                "created_at": t.created_at,
            }
            for t in tasks.order_by("-created_at", "-pk")[:ROWS]
        ]
    )


TOOLS: dict[str, Tool] = {
    "search": Tool(
        "Search everything (mail, files, Outline, GitHub, todos, matters, support cases, "
        "researches, facts). argument: keywords or a question.",
        _search,
    ),
    "read_source": Tool("Read one source's text. argument: its URN.", _read_source),
    "list_todos": Tool("Christian's open todos, most urgent first. argument: empty.", _list_todos),
    "list_matters": Tool("Open matters (Vorgänge). argument: empty.", _list_matters),
    "get_matter": Tool("One matter with its items. argument: its URN.", _get_matter),
    "list_proposals": Tool(
        "Proposals waiting for approval or a decision. argument: empty.", _list_proposals
    ),
    "list_tasks": Tool("The latest tasks and their state. argument: empty.", _list_tasks),
}


def descriptions() -> dict[str, str]:
    return {name: tool.description for name, tool in TOOLS.items()}


def run(name: str, argument: str, *, user) -> Outcome:
    return TOOLS[name].run(user, argument[:ARGUMENT_MAX])
