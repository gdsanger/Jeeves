"""Points of a skill's result on a matter, taken over by a click (ADR 0103).

A skill on a matter writes nothing (ADR 0065). Some results list points a person may want to
act on, such as the conversation analysis (``matter-conversation``): its ``todos`` and its
``problems``. This module is the only place that turns such a point into something:

- a **todo** (``todos.capture``) with a text built by code from the point (title, detail, who,
  when, and which file and run it came from), attached to the matter like "Aufgabe zum
  Vorgang anlegen" (ADR 0042, ADR 0065). The qualification then runs as for every todo;
- a **support case** (``support.create``) from a problem, with the matter as reference and the
  analysed file as the case's file (ADR 0078); issue and answer still leave Jeeves only as
  proposals of category C.

Nothing happens before the click, and nothing is chosen by a model: the person picks the
point, code builds the text. Each point is taken at most once (``ResultTake``, unique per run,
list and position), so a second click or "alle übernehmen" never makes a duplicate. Only a
successful run of a task that the matter itself started counts.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction

from jeeves.audit import service as audit
from jeeves.context.models import Matter
from jeeves.skills.models import SkillRun

from . import matters, support, todos
from .models import ResultTake, Task

TODOS_MAX = 20
PROBLEMS_MAX = 10
TITLE_MAX = 200
DETAIL_MAX = 1500
SHORT_MAX = 100


class PointError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit] if not isinstance(value, dict) else ""


def _detail(value) -> str:
    return str(value or "").strip()[:DETAIL_MAX] if isinstance(value, str) else ""


def points(result) -> dict:
    """The points a result offers, cleaned by code: ``todos`` (title, detail, owner, due) and
    ``problems`` (title, detail). Entries without a title are dropped; the lists are capped."""
    result = result if isinstance(result, dict) else {}
    found_todos = []
    for entry in result.get("todos") or []:
        if not isinstance(entry, dict) or not _text(entry.get("title"), TITLE_MAX):
            continue
        found_todos.append(
            {
                "title": _text(entry.get("title"), TITLE_MAX),
                "detail": _detail(entry.get("detail")),
                "owner": _text(entry.get("owner"), SHORT_MAX),
                "due": _text(entry.get("due"), SHORT_MAX),
            }
        )
        if len(found_todos) >= TODOS_MAX:
            break
    found_problems = []
    for entry in result.get("problems") or []:
        if not isinstance(entry, dict) or not _text(entry.get("title"), TITLE_MAX):
            continue
        found_problems.append(
            {
                "title": _text(entry.get("title"), TITLE_MAX),
                "detail": _detail(entry.get("detail")),
            }
        )
        if len(found_problems) >= PROBLEMS_MAX:
            break
    return {"todos": found_todos, "problems": found_problems}


def taken(matter: Matter) -> dict:
    """``{(run_urn, kind, position): target_urn}`` for every point taken on the matter."""
    return {
        (t.run_urn, t.kind, t.position): t.target_urn
        for t in ResultTake.objects.filter(matter_urn=str(matter.urn))
    }


def _run(matter: Matter, run_id: int) -> SkillRun:
    """A successful run of a task this matter started; anything else is refused."""
    run = SkillRun.objects.filter(pk=run_id, on_behalf_of=matter.on_behalf_of).first()
    if run is None or run.status != SkillRun.Status.OK:
        raise PointError("No such result on the matter.", reason="run")
    task_id = run.task_urn.removeprefix("jeeves:task:")
    if (
        not task_id.isdigit()
        or not Task.objects.filter(
            pk=int(task_id), kind=Task.Kind.SKILL, origin_urn=str(matter.urn)
        ).exists()
    ):
        raise PointError("No such result on the matter.", reason="run")
    return run


def _origin(run: SkillRun) -> str:
    name = str((run.inputs or {}).get("filename") or "").strip()
    where = f"„{name}“" if name else "der Auswertung"
    return f"Aus {where} ({run.urn})"


def todo_text(point: dict, run: SkillRun, matter: Matter, position: int) -> str:
    """The todo's raw text, built by code. It never changes afterwards (ADR 0042)."""
    lines = [point["title"]]
    if point["detail"]:
        lines += ["", point["detail"]]
    extra = []
    if point["owner"]:
        extra.append(f"Wer: {point['owner']}")
    if point["due"]:
        extra.append(f"Bis: {point['due']}")
    if extra:
        lines += ["", " · ".join(extra)]
    lines += [
        "",
        f"Vorgang: {matter.title} ({matter.urn})",
        f"{_origin(run)}, Punkt {position + 1}",
    ]
    return "\n".join(lines)


def _record(action: str, matter: Matter, *, by_user, details: dict) -> None:
    audit.record(
        action=f"orchestration.{action}",
        on_behalf_of=matter.on_behalf_of,
        actor_user=by_user,
        object_urn=matter.urn,
        contexts=list(matter.contexts or []),
        details=details,
    )


def take_todos(matter: Matter, run_id: int, positions, *, by_user) -> list:
    """Todos from the chosen points (or all, if ``positions`` is ``None``). Points already
    taken are skipped; returns the todos made now."""
    run = _run(matter, run_id)
    offered = points(run.result)["todos"]
    wanted = range(len(offered)) if positions is None else positions
    already = {
        t.position
        for t in ResultTake.objects.filter(run_urn=str(run.urn), kind=ResultTake.Kind.TODO)
    }
    made = []
    for position in dict.fromkeys(wanted):
        if not isinstance(position, int) or not 0 <= position < len(offered):
            raise PointError("No such point.", reason="point")
        if position in already:
            continue
        try:
            with transaction.atomic():
                ResultTake.objects.create(
                    on_behalf_of=matter.on_behalf_of,
                    matter_urn=str(matter.urn),
                    run_urn=str(run.urn),
                    kind=ResultTake.Kind.TODO,
                    position=position,
                    target_urn="",
                )
                todo = todos.capture(
                    todo_text(offered[position], run, matter, position), by_user=by_user
                )
                matters.attach(matter, str(todo.urn), by_user=by_user)
                ResultTake.objects.filter(
                    run_urn=str(run.urn), kind=ResultTake.Kind.TODO, position=position
                ).update(target_urn=str(todo.urn))
        except IntegrityError:
            continue  # a parallel click took it first
        made.append(todo)
    if made:
        _record(
            "matter_points_taken",
            matter,
            by_user=by_user,
            details={"run": str(run.urn), "kind": "todo", "count": len(made)},
        )
    return made


def support_text(point: dict, run: SkillRun, matter: Matter, position: int) -> str:
    lines = [point["title"]]
    if point["detail"]:
        lines += ["", point["detail"]]
    lines += ["", f"Vorgang: {matter.title}", f"{_origin(run)}, Problem {position + 1}"]
    return "\n".join(lines)


def take_problem(matter: Matter, run_id: int, position: int, *, by_user):
    """A support case from one problem, with the matter and the analysed file as references."""
    run = _run(matter, run_id)
    offered = points(run.result)["problems"]
    if not isinstance(position, int) or not 0 <= position < len(offered):
        raise PointError("No such point.", reason="point")
    if ResultTake.objects.filter(
        run_urn=str(run.urn), kind=ResultTake.Kind.SUPPORT, position=position
    ).exists():
        raise PointError("Already taken.", reason="taken")
    upload_urn = str((run.inputs or {}).get("upload_urn") or "")
    with transaction.atomic():
        ResultTake.objects.create(
            on_behalf_of=matter.on_behalf_of,
            matter_urn=str(matter.urn),
            run_urn=str(run.urn),
            kind=ResultTake.Kind.SUPPORT,
            position=position,
            target_urn="",
        )
        case = support.create(
            support_text(offered[position], run, matter, position),
            by_user=by_user,
            matter_urn=str(matter.urn),
            upload_urns=[upload_urn] if upload_urn.startswith("jeeves:upload:") else [],
        )
        ResultTake.objects.filter(
            run_urn=str(run.urn), kind=ResultTake.Kind.SUPPORT, position=position
        ).update(target_urn=str(case.urn))
        _record(
            "matter_points_taken",
            matter,
            by_user=by_user,
            details={"run": str(run.urn), "kind": "support", "count": 1},
        )
    return case


def annotate(matter: Matter, results_: list[dict]) -> list[dict]:
    """Add each result's points to the matter's result rows (``matters.results``), with what
    a click already made of them: ``todos`` and ``problems``, each point with its
    ``position`` and ``target`` (the todo's or case's URN, empty if not taken yet)."""
    done = taken(matter)
    for row in results_:
        run = row.get("run")
        found = (
            points(run.result)
            if run is not None and run.status == SkillRun.Status.OK
            else {"todos": [], "problems": []}
        )
        for kind, key in ((ResultTake.Kind.TODO, "todos"), (ResultTake.Kind.SUPPORT, "problems")):
            row[key] = [
                {
                    **point,
                    "position": i,
                    "target": done.get((str(run.urn), kind, i), "") if run is not None else "",
                }
                for i, point in enumerate(found[key])
            ]
        row["todos_open"] = sum(1 for p in row["todos"] if not p["target"])
        row["agreements"] = (
            [
                _text(a, 400)
                for a in (run.result or {}).get("agreements") or []
                if isinstance(a, str) and a.strip()
            ][:15]
            if run is not None and isinstance(run.result, dict)
            else []
        )
    return results_
