"""The chat's read tools (ADR 0146): a list fixed in code. Changes: ``chat_changes``.

A tool returns its result for the model and the things it named (``refs``: URN to label and app
path), so the reply can link only to what code returned. Everything is read for the person the
conversation belongs to.

``Outcome.foreign`` says that the result holds text the person did not write. When in doubt it
is foreign: sources, matters (their items), support cases, researches and proposals always are.
A todo is the person's own only if they typed it (``Todo.own_words``); of such a todo the model
gets the typed words, not the title or description a skill wrote after reading the context.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from django.db.models import Q
from django.urls import reverse

from jeeves.approvals.models import Proposal
from jeeves.context import matters as context_matters
from jeeves.context import service as context
from jeeves.core.urn import URN, InvalidURN

from . import chat_runs, matters, todos
from . import search as global_search
from .chat_changes import ChangeError
from .models import Task, Todo

SOURCE_CHARS = 8_000
ARGUMENT_MAX = 500
ROWS = 30
WORDS_CHARS = 300


@dataclass
class Outcome:
    result: object
    refs: dict[str, dict] = field(default_factory=dict)
    foreign: bool = False
    choices: list[str] = field(default_factory=list)

    def ref(self, urn, label: str, path: str) -> str:
        self.refs[str(urn)] = {"label": str(label)[:120], "path": path}
        return str(urn)


@dataclass(frozen=True)
class Tool:
    description: str
    run: Callable


def _source_path(urn: str) -> str:
    return reverse("web:source", args=[urn])


def _todo_row(out: Outcome, todo: Todo, **extra) -> dict:
    title = " ".join(todo.text.split())[:WORDS_CHARS] if todo.own_words else todo.title
    if not todo.own_words:
        out.foreign = True
    path = reverse("web:todo", args=[todo.pk])
    return {
        "urn": out.ref(todo.urn, title, path),
        "number": todo.pk,
        "title": title,
        "status": todo.status,
        **extra,
    }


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
        "todos": [_todo_row(out, h.obj) for h in found.todos],
        "matters": rows(found.matters, "web:matter", lambda m: m.title),
        "support_cases": rows(found.support_cases, "web:support_case", lambda c: c.title),
        "researches": rows(found.researches, "web:research", lambda r: r.display_title),
        "facts": [f.text for f in found.facts],
    }
    out.foreign = out.foreign or any(
        (found.sources, found.matters, found.support_cases, found.researches)
    )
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
    out.foreign = True
    return out


def _list_todos(user, argument: str) -> Outcome:
    """All open todos, or only those that hold every given word or have the given number. The
    narrow form keeps todos from other sources out of the conversation."""
    out = Outcome({})
    number = argument.lstrip("#")
    if argument:
        found = Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN)
        if number.isdigit():
            found = found.filter(pk=int(number))
        else:
            for word in argument.split():
                found = found.filter(Q(title__icontains=word) | Q(text__icontains=word))
    else:
        found = [entry["todo"] for entry in todos.open_todos(user)]
    out.result = [
        _todo_row(out, t, priority=t.priority, due_on=t.due_on, follow_up_on=t.follow_up_on)
        for t in found[:ROWS]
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
    out.foreign = bool(out.result)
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
        "dated_notes": matters.note_rows(matter)[:ROWS],
        "items": items,
        "summary": stand["summary"] if stand else "",
    }
    out.foreign = True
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
    out.foreign = bool(out.result)
    return out


def _read_proposal(user, argument: str) -> Outcome:
    out = Outcome({})
    pk = argument.removeprefix("jeeves:proposal:")
    proposal = Proposal.objects.filter(pk=pk, on_behalf_of=user).first() if pk.isdigit() else None
    if proposal is None:
        out.result = {"error": "Unknown proposal."}
        return out
    out.ref(proposal.urn, proposal.title, reverse("web:proposal", args=[proposal.pk]))
    out.result = {
        "urn": str(proposal.urn),
        "title": proposal.title,
        "status": proposal.status,
        "summary": proposal.summary,
        "actions": [
            {
                "tool": a.get("tool"),
                "arguments": {k: v for k, v in (a.get("arguments") or {}).items() if k != "html"},
            }
            for a in proposal.actions
        ],
    }
    out.foreign = True
    return out


def _list_skills(user, argument: str) -> Outcome:
    try:
        return Outcome(chat_runs.skills_for(user, argument))
    except ChangeError as exc:
        return Outcome({"error": str(exc)})


def _find_address(user, argument: str) -> Outcome:
    out = Outcome({})
    if not argument:
        out.result = {"error": "Give a name in 'argument'."}
        return out
    contacts, out.choices = chat_runs.find_address(user, argument)
    for c in contacts:
        path = reverse("web:entity", args=[c.pop("entity")])
        out.ref(f"mailto:{c['address']}", f"{c['name']} <{c['address']}>", path)
    out.result = {"contacts": contacts, "offered_to_him_as_buttons": len(out.choices)}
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
    "list_todos": Tool(
        "Christian's open todos, most urgent first. argument: empty for all, or words or the "
        "number of the todo he means. To act on one todo, always narrow it down.",
        _list_todos,
    ),
    "list_matters": Tool("Open matters (Vorgänge). argument: empty.", _list_matters),
    "get_matter": Tool("One matter with its items. argument: its URN.", _get_matter),
    "list_proposals": Tool(
        "Proposals waiting for approval or a decision. argument: empty.", _list_proposals
    ),
    "read_proposal": Tool("One proposal with its text. argument: its URN.", _read_proposal),
    "list_skills": Tool(
        "The skills that can be started on a mail, file, matter or open todo. argument: its URN.",
        _list_skills,
    ),
    "find_address": Tool(
        "Mail addresses of a person or company by name. argument: the name.", _find_address
    ),
    "list_tasks": Tool("The latest tasks and their state. argument: empty.", _list_tasks),
}


def descriptions() -> dict[str, str]:
    return {name: tool.description for name, tool in TOOLS.items()}


def run(name: str, argument: str, *, user) -> Outcome:
    return TOOLS[name].run(user, argument[:ARGUMENT_MAX])
