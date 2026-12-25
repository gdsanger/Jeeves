"""What the chat may change (ADR 0146): Christian's own todos and matters, nothing else.

The model names a tool and its arguments; code checks them, resolves the target and writes
through ``todos`` and ``matters``. A target counts only if code returned it in this
conversation (``known``). Creating and attaching run at once. Changing or completing an existing
todo runs at once only while the conversation holds no foreign text; otherwise the prepared
change waits as a tile for the person's click, bound to the state the todo had (``before``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from django.urls import reverse
from django.utils.translation import gettext as _
from jsonschema import Draft202012Validator

from jeeves.context import matters as context_matters
from jeeves.context.models import Matter, MatterItem
from jeeves.core.urn import URN, InvalidURN

from . import matters, todos
from .models import ChatChange, Todo

NOTE_MAX = 2_000
WORDS_MAX = 1_000
WORDS_MESSAGES = 3
ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class ChangeError(Exception):
    """The change is refused; the text goes back to the model. ``choices`` are messages code
    offers the person as buttons."""

    def __init__(self, message: str, *, choices: list[str] | None = None):
        super().__init__(message)
        self.choices = choices or []


def addresses_in(text: str) -> set[str]:
    return {a.lower() for a in ADDRESS.findall(text or "")}


@dataclass
class Ledger:
    """What this conversation knows, collected by code; the only source of targets."""

    urns: set[str] = field(default_factory=set)  # returned by a tool, or his files
    proposals: set[str] = field(default_factory=set)  # made in this conversation
    typed: list[str] = field(default_factory=list)  # Christian's messages, oldest first
    read_addresses: set[str] = field(default_factory=set)  # mail addresses in tool results

    @property
    def addresses(self) -> set[str]:
        return {a for text in self.typed for a in addresses_in(text)}

    def said(self, word: str) -> bool:
        return any(
            re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE)
            for text in self.typed
        )

    def words(self) -> str:
        """Christian's latest messages as the hint for a skill; the newest always fits."""
        return "\n".join(self.typed[-WORDS_MESSAGES:])[-WORDS_MAX:].strip()


@dataclass
class Prepared:
    arguments: dict
    target_urn: str = ""
    label: str = ""
    path: str = ""
    before: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Change:
    description: str
    schema: dict
    prepare: Callable  # (user, arguments, known) -> Prepared
    apply: Callable  # (user, Prepared, own_words) -> Prepared, with the target it wrote
    # After foreign text: always, or decided from the prepared change.
    needs_click: bool | Callable = False

    def waits(self, prepared: Prepared) -> bool:
        return self.needs_click(prepared) if callable(self.needs_click) else self.needs_click


def _schema(required: list[str], **properties) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


TEXT = {"type": "string"}


def _id(urn: str, kind: str) -> int:
    try:
        parsed = URN.parse(urn)
    except InvalidURN:
        parsed = None
    if (
        parsed is None
        or (parsed.system, parsed.type) != ("jeeves", kind)
        or not parsed.id.isdigit()
    ):
        raise ChangeError(f"'{urn[:100]}' is not the URN of a {kind}.")
    return int(parsed.id)


def _known(urn: str, known: Ledger) -> None:
    if urn not in known.urns:
        raise ChangeError("Unknown URN. Look the item up with a tool first, then use its URN.")


def _day(value: str) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ChangeError("A date must be YYYY-MM-DD, or empty to clear it.") from exc


def snapshot(todo: Todo) -> dict:
    return {
        "title": todo.title,
        "description": todo.description,
        "priority": todo.priority,
        "due_on": todo.due_on.isoformat() if todo.due_on else None,
        "follow_up_on": todo.follow_up_on.isoformat() if todo.follow_up_on else None,
        "status": todo.status,
    }


def _open_todo(user, arguments: dict, known: Ledger) -> Todo:
    urn = arguments["urn"]
    pk = _id(urn, "todo")
    _known(urn, known)
    todo = Todo.objects.select_for_update().filter(pk=pk, on_behalf_of=user).first()
    if todo is None or not todo.is_open:
        raise ChangeError("This todo is not open.")
    return todo


def _on_todo(todo: Todo, arguments: dict) -> Prepared:
    return Prepared(
        arguments=arguments,
        target_urn=str(todo.urn),
        label=todo.title,
        path=reverse("web:todo", args=[todo.pk]),
        before=snapshot(todo),
    )


def _todo(prepared: Prepared) -> Todo:
    return Todo.objects.get(pk=_id(prepared.target_urn, "todo"))


# Todos --------------------------------------------------------------------------------------


def _prepare_create_todo(user, arguments: dict, known: Ledger) -> Prepared:
    text = arguments["text"].strip()
    if not text or len(text) > todos.TEXT_MAX:
        raise ChangeError(f"The text must have 1 to {todos.TEXT_MAX} characters.")
    return Prepared(arguments={"text": text})


def _create_todo(user, prepared: Prepared, own_words: bool) -> Prepared:
    todo = todos.capture(prepared.arguments["text"], by_user=user, own_words=own_words)
    prepared.target_urn = str(todo.urn)
    prepared.label = todo.title
    prepared.path = reverse("web:todo", args=[todo.pk])
    return prepared


def _prepare_update_todo(user, arguments: dict, known: Ledger) -> Prepared:
    todo = _open_todo(user, arguments, known)
    data: dict = {}
    if "title" in arguments:
        title = " ".join(arguments["title"].split())
        if not title or len(title) > todos.TITLE_MAX:
            raise ChangeError(f"The title must have 1 to {todos.TITLE_MAX} characters.")
        data["title"] = title
    if "note" in arguments and arguments["note"].strip():
        data["note"] = arguments["note"].strip()[:NOTE_MAX]
    if "priority" in arguments:
        data["priority"] = arguments["priority"]
    if "due_on" in arguments:
        data["due_on"] = _day(arguments["due_on"])
    before = snapshot(todo)
    data = {k: v for k, v in data.items() if k == "note" or before[k] != v}
    if not data:
        raise ChangeError("Nothing would change.")
    return _on_todo(todo, data)


def _update_todo(user, prepared: Prepared, own_words: bool) -> Prepared:
    todo = _todo(prepared)
    data = dict(prepared.arguments)
    if "note" in data:
        data["description"] = "\n\n".join(p for p in (todo.description, data.pop("note")) if p)
    if data.get("due_on"):
        data["due_on"] = date.fromisoformat(data["due_on"])
    todos.update(todo, data, by_user=user)
    return prepared


def _prepare_follow_up(user, arguments: dict, known: Ledger) -> Prepared:
    todo = _open_todo(user, arguments, known)
    day = _day(arguments["day"])
    if snapshot(todo)["follow_up_on"] == day:
        raise ChangeError("Nothing would change.")
    return _on_todo(todo, {"follow_up_on": day})


def _follow_up(user, prepared: Prepared, own_words: bool) -> Prepared:
    day = prepared.arguments["follow_up_on"]
    todos.set_follow_up(_todo(prepared), date.fromisoformat(day) if day else None, by_user=user)
    return prepared


def _prepare_complete(user, arguments: dict, known: Ledger) -> Prepared:
    return _on_todo(_open_todo(user, arguments, known), {})


def _complete(user, prepared: Prepared, own_words: bool) -> Prepared:
    todos.done(_todo(prepared), by_user=user)
    return prepared


# Matters ------------------------------------------------------------------------------------


def _prepare_create_matter(user, arguments: dict, known: Ledger) -> Prepared:
    title = " ".join(arguments["title"].split())
    if not title or len(title) > matters.TITLE_MAX:
        raise ChangeError(f"The title must have 1 to {matters.TITLE_MAX} characters.")
    return Prepared(arguments={"title": title, "notes": arguments.get("notes", "").strip()})


def _create_matter(user, prepared: Prepared, own_words: bool) -> Prepared:
    matter = matters.create(**prepared.arguments, by_user=user)
    prepared.target_urn = str(matter.urn)
    prepared.label = matter.title
    prepared.path = reverse("web:matter", args=[matter.pk])
    return prepared


def _prepare_attach(user, arguments: dict, known: Ledger) -> Prepared:
    matter_urn, item_urn = arguments["matter_urn"], arguments["item_urn"]
    pk = _id(matter_urn, "matter")
    _known(matter_urn, known)
    _known(item_urn, known)
    matter = matters.get(pk, user)
    if matter is None or matter.status not in Matter.OPEN:
        raise ChangeError("This matter is not open.")
    info = context_matters.describe(item_urn)
    if not info.known:
        raise ChangeError("Only sources and todos can be attached.")
    if context_matters.attached(matter).filter(urn=item_urn).exists():
        raise ChangeError("It is already attached.")
    return Prepared(
        arguments={"item_urn": item_urn, "item": info.title},
        target_urn=matter_urn,
        label=matter.title,
        path=reverse("web:matter", args=[matter.pk]),
    )


def _attach(user, prepared: Prepared, own_words: bool) -> Prepared:
    matter = matters.get(_id(prepared.target_urn, "matter"), user)
    matters.attach(
        matter, prepared.arguments["item_urn"], by_user=user, via=MatterItem.Via.CHAT.value
    )
    return prepared


CHANGES: dict[str, Change] = {
    "create_todo": Change(
        "Capture a todo. Put everything Christian said into the text, dates included; Jeeves "
        "works out title, priority and due date from it.",
        _schema(["text"], text=TEXT),
        _prepare_create_todo,
        _create_todo,
    ),
    "update_todo": Change(
        "Change an open todo: title, priority (1 high to 4 low), due_on (YYYY-MM-DD, empty "
        "clears it), note (added to the description). Give only what changes.",
        _schema(
            ["urn"],
            urn=TEXT,
            title=TEXT,
            note=TEXT,
            priority={"type": "integer", "minimum": 1, "maximum": 4},
            due_on=TEXT,
        ),
        _prepare_update_todo,
        _update_todo,
        needs_click=True,
    ),
    "set_follow_up": Change(
        "Set the day an open todo comes up again (Wiedervorlage), YYYY-MM-DD; empty clears it.",
        _schema(["urn", "day"], urn=TEXT, day=TEXT),
        _prepare_follow_up,
        _follow_up,
        needs_click=True,
    ),
    "complete_todo": Change(
        "Mark an open todo as done.",
        _schema(["urn"], urn=TEXT),
        _prepare_complete,
        _complete,
        needs_click=True,
    ),
    "create_matter": Change(
        "Create a matter (Vorgang) for a topic.",
        _schema(["title"], title=TEXT, notes=TEXT),
        _prepare_create_matter,
        _create_matter,
    ),
    "add_to_matter": Change(
        "Attach a source or todo to an open matter.",
        _schema(["matter_urn", "item_urn"], matter_urn=TEXT, item_urn=TEXT),
        _prepare_attach,
        _attach,
    ),
}


def descriptions() -> dict[str, str]:
    return {
        name: f"{change.description} argument: a JSON object with "
        + json.dumps(change.schema["properties"])
        + f", required: {', '.join(change.schema['required'])}."
        for name, change in CHANGES.items()
    }


def prepare(name: str, argument: str, *, user, known: Ledger) -> Prepared:
    """Check the model's arguments and resolve the target. Raises ``ChangeError``."""
    change = CHANGES[name]
    try:
        arguments = json.loads(argument)
    except ValueError as exc:
        raise ChangeError("'argument' must be a JSON object.") from exc
    errors = list(Draft202012Validator(change.schema).iter_errors(arguments))
    if errors:
        raise ChangeError(f"Invalid arguments: {errors[0].message[:200]}")
    return change.prepare(user, arguments, known)


def apply(name: str, prepared: Prepared, *, user, own_words: bool) -> Prepared:
    return CHANGES[name].apply(user, prepared, own_words)


def is_current(change: ChatChange) -> bool:
    """Whether the todo still is as the tile shows it: title, status and the fields the change
    replaces (locks the row). Another confirmed tile on the same todo does not spoil this one."""
    todo = (
        Todo.objects.select_for_update()
        .filter(
            pk=_id(change.target_urn, "todo"),
            on_behalf_of=change.message.conversation.on_behalf_of,
        )
        .first()
    )
    if todo is None:
        return False
    now = snapshot(todo)
    touched = {"title", "status", *(k for k in change.arguments if k in now)}
    return all(now[k] == change.before[k] for k in touched)


# What the person reads --------------------------------------------------------------------


def _date(value) -> str:
    return f"{date.fromisoformat(value):%d.%m.%Y}" if value else "–"


def headline(change: ChatChange) -> str:
    return {
        "create_todo": _("Aufgabe anlegen"),
        "update_todo": _("Aufgabe ändern"),
        "set_follow_up": _("Wiedervorlage setzen"),
        "complete_todo": _("Aufgabe erledigen"),
        "create_matter": _("Vorgang anlegen"),
        "add_to_matter": _("Zum Vorgang hinzufügen"),
        "start_skill": change.arguments.get("skill_label", ""),
        "revise_proposal": _("Neue Fassung"),
        "propose_mail": _("Mail"),
    }.get(change.tool, change.tool)


def details(change: ChatChange) -> list[str]:
    """What changes, old to new, written by code from the stored change."""
    new, old = change.arguments, change.before
    priorities = dict(Todo.PRIORITIES)
    lines = []
    if change.tool == "update_todo":
        if "title" in new:
            lines.append(_("Titel: %(new)s") % {"new": new["title"]})
        if "priority" in new:
            lines.append(
                _("Priorität: %(old)s → %(new)s")
                % {"old": priorities[old["priority"]], "new": priorities[new["priority"]]}
            )
        if "due_on" in new:
            lines.append(
                _("Fällig: %(old)s → %(new)s")
                % {"old": _date(old["due_on"]), "new": _date(new["due_on"])}
            )
        if "note" in new:
            lines.append(_("Notiz dazu: %(new)s") % {"new": new["note"]})
    elif change.tool == "set_follow_up":
        lines.append(
            _("Wiedervorlage: %(old)s → %(new)s")
            % {"old": _date(old["follow_up_on"]), "new": _date(new["follow_up_on"])}
        )
    elif change.tool == "add_to_matter":
        lines.append(new["item"])
    elif change.tool == "start_skill" and change.status == change.Status.WAITING:
        lines.append(_("Die Aufgabe wird damit übergeben und verlässt die offene Liste."))
    return lines
