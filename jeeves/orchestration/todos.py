"""Todos: Christian's tasks, held in Jeeves (ADR 0042).

- ``capture`` keeps the person's words as a ``Todo`` in one step: no required field but the
  text, so it takes seconds on the phone. It indexes the todo for keyword search (embeddings
  follow with ``jeeves:reindex``; capturing never waits for the embedding host), records one
  audit entry, offers the hand-over skills (``suggest_for: [todo]``) and queues the
  qualification.
- Qualification is a skill (``JEEVES_TODO_QUALIFY_SKILL``) that reads the todo in its own
  ``<todo>`` section plus hits from Jeeves' context and the Agira projects. It never writes:
  ``apply_qualification`` (code) copies title, description, priority, due date, product and a
  recommendation into the todo, validated field by field. The raw ``text`` never changes, and a
  qualification that finishes after the person edited the todo is not applied.
- A todo ends in Jeeves (``done``) or is handed over: a click on a suggestion starts the
  hand-over skill, whose proposal waits in the inbox like every write (category C). The todo
  can be reopened if that proposal is rejected.
- A todo Christian does himself often waits for someone else (ADR 0055). ``follow_up_on`` is
  the day he wants to see it again: from then on it shows under "Heute & morgen" until he sets
  a new day or closes it. ``draft_reminder`` starts the reminder skill
  (``JEEVES_TODO_REMINDER_SKILL``) for one recipient he typed and one of his mailboxes he chose;
  its proposal saves the mail as an Outlook draft after his approval, never sends it.
"""

from __future__ import annotations

from datetime import date

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from jeeves.audit import service as audit
from jeeves.connections.models import Connection, Mailbox, MailMessage
from jeeves.context import service as context
from jeeves.skills.models import SkillRun

from . import service
from .models import Suggestion, Task, Todo

TEXT_MAX = 4000
TITLE_MAX = 200
OPEN_SHOWN = 50


class TodoError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def handover_candidates() -> list:
    return service.candidates_for("todo")


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:TITLE_MAX]


def _index(todo: Todo) -> None:
    """The todo as one text for the context index and for skills (``<todo>`` section)."""
    parts = [f"Titel: {todo.title}"]
    meta = [f"Priorität: {todo.get_priority_display()}"]
    if todo.due_on:
        meta.append(f"Fällig am: {todo.due_on.isoformat()}")
    if todo.follow_up_on:
        meta.append(f"Wiedervorlage am: {todo.follow_up_on.isoformat()}")
    if todo.product:
        meta.append(f"Produkt: {todo.product}")
    meta.append(f"Erfasst am: {timezone.localtime(todo.created_at):%Y-%m-%d %H:%M}")
    parts.append(" · ".join(meta))
    if todo.description:
        parts.append(todo.description)
    parts.append(f"Ursprünglich notiert:\n{todo.text}")
    context.index_text(
        str(todo.urn), kind="todo", title=todo.title, text="\n\n".join(parts), embed=False
    )


def capture(text: str, *, by_user, own_words: bool = False) -> Todo:
    """Keep the text as a todo, offer the hand-overs and queue the qualification.

    ``own_words``: the caller knows that the person typed the text (ADR 0146); a text built
    from a mail, a file or another source is never marked so."""
    text = (text or "").strip()
    if not text:
        raise TodoError("A todo needs text.", reason="empty")
    if len(text) > TEXT_MAX:
        raise TodoError("The todo is too long.", reason="too_long")
    with transaction.atomic():
        todo = Todo.objects.create(
            text=text, title=_first_line(text), own_words=own_words, on_behalf_of=by_user
        )
        _index(todo)
        audit.record(
            action="orchestration.todo_captured",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=todo.urn,
            details={"length": len(text)},
        )
        service.offer(
            str(todo.urn),
            handover_candidates(),
            inputs={"todo_urn": str(todo.urn)},
            ranking_inputs={"kind": "todo", "todo_urn": str(todo.urn)},
            instruction=False,
            by_user=by_user,
        )
        qualify(todo, by_user=by_user)
    return todo


def qualify(todo: Todo, *, by_user) -> Task | None:
    """Queue the qualification skill for an open todo. Nothing is changed before it returns."""
    skill = settings.JEEVES_TODO_QUALIFY_SKILL
    if not skill or todo.status != Todo.Status.OPEN:
        return None
    with transaction.atomic():
        task = service.submit(
            Task.Kind.SKILL,
            skill,
            {"todo_urn": str(todo.urn)},
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(todo.urn),
            followup=Task.Followup.QUALIFY_TODO,
        )
        Todo.objects.filter(pk=todo.pk).update(
            qualification=Todo.Qualification.RUNNING, qualification_error=""
        )
    return task


def _todo_of(urn: str) -> Todo | None:
    todo_id = str(urn).removeprefix(service.TODO_URN_PREFIX)
    return Todo.objects.filter(pk=int(todo_id)).first() if todo_id.isdigit() else None


def _text(value, limit: int) -> str | None:
    return " ".join(value.split())[:limit] if isinstance(value, str) and value.strip() else None


def _due(value) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _failure(run) -> str:
    """Why a qualification run gave nothing usable, as a short code (metadata, no model text)."""
    if run is None:
        return "timeout"
    if run.status == SkillRun.Status.UNCLEAR:
        return "unclear"
    return (run.error_type or run.status or "error")[:100]


def apply_qualification(task: Task, run) -> bool:
    """Copy a qualification result into its todo, field by field (code, not the model, writes).

    Not applied if the todo was closed or edited by the person after the task was queued.
    Returns whether anything was applied.
    """
    with transaction.atomic():
        todo = _todo_of(task.origin_urn)
        if todo is None:
            return False
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        result = run.result if run is not None else None
        if run is None or run.status != SkillRun.Status.OK or not isinstance(result, dict):
            todo.qualification = Todo.Qualification.FAILED
            todo.qualification_error = _failure(run)
            todo.save(update_fields=["qualification", "qualification_error"])
            return False
        if todo.status != Todo.Status.OPEN or (todo.edited_at and todo.edited_at > task.created_at):
            todo.qualification = Todo.Qualification.DONE
            todo.save(update_fields=["qualification"])
            return False
        todo.title = _text(result.get("title"), TITLE_MAX) or todo.title
        description = result.get("description")
        if isinstance(description, str) and description.strip():
            todo.description = description.strip()[:8000]
        priority = result.get("priority")
        if isinstance(priority, int) and not isinstance(priority, bool) and 1 <= priority <= 4:
            todo.priority = priority
        todo.due_on = _due(result.get("due_on")) or todo.due_on
        todo.product = _text(result.get("product"), 100) or ""
        next_step = result.get("next_step")
        todo.next_step = next_step if next_step in Todo.Next.values else ""
        todo.next_reason = _text(result.get("next_reason"), 300) or ""
        todo.qualification = Todo.Qualification.DONE
        todo.qualification_error = ""
        todo.qualified_at = timezone.now()
        todo.save()
        _index(todo)
        audit.record(
            action="orchestration.todo_qualified",
            on_behalf_of=todo.on_behalf_of,
            object_urn=todo.urn,
            skill=f"skill:{run.skill}",
            details={"run": str(run.urn)},
        )
    return True


EDITABLE = (
    "title",
    "description",
    "priority",
    "due_on",
    "follow_up_on",
    "product",
    "estimate_minutes",
    "not_before",
    "blocked_by",
    "splittable",
)


def update(todo: Todo, data: dict, *, by_user) -> Todo:
    """The person's own edit: title, description, priority, due date, follow-up, product and
    the planning fields of the day plan (ADR 0121)."""
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        for field in EDITABLE:
            if field in data:
                setattr(todo, field, data[field])
        todo.edited_at = timezone.now()
        todo.save()
        _index(todo)
        audit.record(
            action="orchestration.todo_edited",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=todo.urn,
        )
    return todo


def set_follow_up(todo: Todo, day: date | None, *, by_user) -> Todo:
    """The person sets (or clears) the day to see an open todo again."""
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        if todo.status != Todo.Status.OPEN:
            raise TodoError("The todo is no longer open.", reason="not_open")
        todo.follow_up_on = day
        todo.edited_at = timezone.now()
        todo.save(update_fields=["follow_up_on", "edited_at"])
        _index(todo)
        audit.record(
            action="orchestration.todo_follow_up_set",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=todo.urn,
            details={"follow_up_on": day.isoformat() if day else None},
        )
    return todo


def reminder_mailboxes() -> list[Mailbox]:
    """The mailboxes a reminder can be drafted in: one per address of an active Microsoft 365
    connection (a mailbox watched in several folders is one sender)."""
    seen: dict[tuple[int, str], Mailbox] = {}
    for mailbox in (
        Mailbox.objects.filter(
            enabled=True,
            connection__kind=Connection.Kind.M365,
            connection__enabled=True,
        )
        .select_related("connection")
        .order_by("address", "pk")
    ):
        seen.setdefault((mailbox.connection_id, mailbox.address.lower()), mailbox)
    return list(seen.values())


def known_addresses(limit: int = 50) -> list[str]:
    """Senders of recent mail, as suggestions for the recipient field. Only a suggestion: the
    recipient is always what the person typed (ADR 0055)."""
    addresses: list[str] = []
    for sender in MailMessage.objects.exclude(sender="").values_list("sender", flat=True)[:500]:
        address = sender.strip().lower()
        if address not in addresses:
            addresses.append(address)
        if len(addresses) >= limit:
            break
    return sorted(addresses)


def draft_reminder(
    todo: Todo,
    *,
    mailbox: Mailbox,
    to: str,
    to_name: str = "",
    hint: str = "",
    follow_up_on: date | None = None,
    by_user,
) -> Task:
    """Queue the reminder skill for an open todo (ADR 0055).

    Mailbox and recipient are the person's choice and become the draft's targets; the skill
    only writes subject and text. Nothing reaches Outlook before the proposal is approved, and
    then only as a draft. A follow-up date given here is set right away.
    """
    skill = settings.JEEVES_TODO_REMINDER_SKILL
    if not skill:
        raise TodoError("No reminder skill configured.", reason="no_reminder_skill")
    if mailbox not in reminder_mailboxes():
        raise TodoError("Mailbox not available.", reason="mailbox")
    to = (to or "").strip()
    try:
        validate_email(to)
    except ValidationError as exc:
        raise TodoError("Invalid recipient.", reason="recipient") from exc
    inputs = {"todo_urn": str(todo.urn), "mailbox_urn": str(mailbox.urn), "to": to}
    if to_name.strip():
        inputs["to_name"] = " ".join(to_name.split())[:200]
    if hint.strip():
        inputs["hint"] = hint.strip()[:1000]
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        if todo.status != Todo.Status.OPEN:
            raise TodoError("The todo is no longer open.", reason="not_open")
        task = service.submit(
            Task.Kind.SKILL,
            skill,
            inputs,
            on_behalf_of=by_user,
            origin=Task.Origin.USER,
            origin_urn=str(todo.urn),
        )
        audit.record(
            action="orchestration.todo_reminder_requested",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=todo.urn,
            details={"task": str(task.urn), "mailbox": str(mailbox.urn)},
        )
        if follow_up_on:
            set_follow_up(todo, follow_up_on, by_user=by_user)
    return task


def _close(todo: Todo, *, to: str, by_user, action: str) -> Todo:
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        if todo.status != Todo.Status.OPEN:
            raise TodoError("The todo is no longer open.", reason="not_open")
        todo.status = to
        todo.closed_at = timezone.now()
        todo.save(update_fields=["status", "closed_at"])
        service.dismiss_suggestions(str(todo.urn), by_user=by_user)
        audit.record(action=action, on_behalf_of=by_user, actor_user=by_user, object_urn=todo.urn)
    return todo


def done(todo: Todo, *, by_user) -> Todo:
    """Done in Jeeves itself; open offers go with it."""
    return _close(todo, to=Todo.Status.DONE, by_user=by_user, action="orchestration.todo_done")


def reopen(todo: Todo, *, by_user) -> Todo:
    """Open a done or handed-over todo again, with its hand-over offers."""
    with transaction.atomic():
        todo = Todo.objects.select_for_update().get(pk=todo.pk)
        if todo.status == Todo.Status.OPEN:
            raise TodoError("The todo is already open.", reason="already_open")
        todo.status = Todo.Status.OPEN
        todo.closed_at = None
        todo.task_urn = ""
        todo.save(update_fields=["status", "closed_at", "task_urn"])
        service.offer(
            str(todo.urn),
            handover_candidates(),
            inputs={"todo_urn": str(todo.urn)},
            ranking_inputs={"kind": "todo", "todo_urn": str(todo.urn)},
            instruction=False,
            by_user=by_user,
        )
        audit.record(
            action="orchestration.todo_reopened",
            on_behalf_of=by_user,
            actor_user=by_user,
            object_urn=todo.urn,
        )
    return todo


def offers(todo: Todo) -> list[Suggestion]:
    return list(
        Suggestion.objects.filter(source_urn=str(todo.urn), status=Suggestion.Status.OFFERED)
    )


def open_todos(user) -> list[dict]:
    """Open todos: most urgent first (priority, then due date, then newest), with their offers."""
    todos = list(
        Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN).order_by(
            "priority", F("due_on").asc(nulls_last=True), "-created_at", "-pk"
        )[:OPEN_SHOWN]
    )
    by_source: dict[str, list[Suggestion]] = {}
    for suggestion in Suggestion.objects.filter(
        on_behalf_of=user,
        status=Suggestion.Status.OFFERED,
        source_urn__in=[str(t.urn) for t in todos],
    ):
        by_source.setdefault(suggestion.source_urn, []).append(suggestion)
    return [{"todo": t, "suggestions": by_source.get(str(t.urn), [])} for t in todos]


def recently_closed(user, limit: int = 8) -> list[Todo]:
    return list(
        Todo.objects.filter(on_behalf_of=user)
        .exclude(status=Todo.Status.OPEN)
        .order_by("-closed_at", "-pk")[:limit]
    )


def open_count(user) -> int:
    return Todo.objects.filter(on_behalf_of=user, status=Todo.Status.OPEN).count()
