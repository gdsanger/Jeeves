"""Archiving uploads (ADR 0061, ADR 0145).

Every upload is in the context and found by the search. Archiving it adds what makes it an
archive entry: a neutral title, the label ``aufbewahren`` and the fields kind, issuer, date,
amount and reference. The archive skill (``JEEVES_ARCHIVE_SKILL``) only reads these fields;
``apply_archive`` (code) archives the upload through ``jeeves.context``. The file itself stays
where the storage put it (content-addressed, ADR 0024); nothing leaves Jeeves.

There is one archive for every document, private or business. Whether it fits is no question: a
run that ends unclear archives the file too, with what is known (at least its file name). Only a
technical failure of the run, or a file gone from the context, archives nothing and fails the
task.

The title is built by code from the fields, never taken from the model, and holds nothing but
kind, issuer (or file name) and date, because it shows in lists and on the dashboard.
"""

from __future__ import annotations

from datetime import date

from django.conf import settings

from jeeves.agents.models import AgentRun
from jeeves.audit import service as audit
from jeeves.context import service as context
from jeeves.core.urn import URN
from jeeves.skills.models import SkillRun
from jeeves.storage.models import Upload

from .models import Task

KIND_LABELS = {
    "rechnung": "Rechnung",
    "beleg": "Beleg",
    "gutschrift": "Gutschrift",
    "mahnung": "Mahnung",
    "vertrag": "Vertrag",
    "bescheid": "Bescheid",
    "sonstiges": "Dokument",
}
PRIVATE_CONTEXT = "privat"
READ = (SkillRun.Status.OK, SkillRun.Status.UNCLEAR)
FIELD_LIMITS = {"issuer": 120, "amount": 40, "reference": 60}


def followup_for(name: str) -> str:
    """The follow-up a skill task needs; ``service.submit`` sets it for every way to start."""
    skill = settings.JEEVES_ARCHIVE_SKILL
    return Task.Followup.ARCHIVE_UPLOAD if skill and name == skill else ""


def _text(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _date(value) -> str:
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) else ""
    except ValueError:
        return ""


def fields_of(result) -> dict:
    """The archive fields of a skill result, cleaned; empty where nothing was read."""
    result = result if isinstance(result, dict) else {}
    kind = result.get("kind") if result.get("kind") in KIND_LABELS else "sonstiges"
    fields = {"kind": kind, "document_date": _date(result.get("document_date"))}
    fields.update({key: _text(result.get(key), limit) for key, limit in FIELD_LIMITS.items()})
    return fields


def title_of(fields: dict, *, filename: str = "") -> str:
    """ "Rechnung · Labor Becker · 03.12.2026": kind, issuer (the file name if none was read)
    and date, nothing else, no reference or tax number."""
    parts = [KIND_LABELS.get(fields.get("kind"), KIND_LABELS["sonstiges"])]
    parts += [name for name in [fields.get("issuer") or filename] if name]
    if fields.get("document_date"):
        parts.append(date.fromisoformat(fields["document_date"]).strftime("%d.%m.%Y"))
    return " · ".join(parts)


def apply_archive(task: Task, run) -> bool:
    """Archive the task's upload with the fields the skill returned (code writes)."""
    if run is None or run.status not in READ:
        return False
    return _archive((task.inputs or {}).get("upload_urn") or task.origin_urn, task, run)


def apply_steps(task: Task, agent_run: AgentRun) -> int:
    """Archive what the case worker's archive steps read (ADR 0101); each step once.

    The step's inputs come from the agent's model, so only a file the task itself names is
    archived (ADR 0025). A step whose archiving failed becomes an error step: the case worker
    must not count it as solved. Steps carry their own mark, so one finished before a crash is
    picked up by the next job. Returns the number of files archived."""
    steps, archived, changed = list(agent_run.steps or []), 0, False
    for i, step in enumerate(steps):
        if (
            (step.get("kind") or "skill") != "skill"
            or not followup_for(step.get("skill", ""))
            or step.get("state") != "done"
            or step.get("status") not in READ
            or "archived" in step
            or not step.get("run_urn")
        ):
            continue
        run = SkillRun.objects.filter(pk=int(URN.parse(step["run_urn"]).id)).first()
        urn = (step.get("inputs") or {}).get("upload_urn")
        done = run is not None and urn in _files(agent_run.inputs) and _archive(urn, task, run)
        steps[i] = {**step, "archived": done}
        if not done:
            steps[i].update(status=SkillRun.Status.ERROR.value, error_type="archive_failed")
        archived += done
        changed = True
    if changed:
        agent_run.steps = steps
        agent_run.save(update_fields=["steps", "updated_at"])
    return archived


def _filename(urn: str) -> str:
    pk = urn.removeprefix("jeeves:upload:")
    if not pk.isdigit():
        return ""
    names = Upload.objects.filter(pk=int(pk)).values_list("original_name", flat=True)
    return names.first() or ""


def _files(inputs) -> set[str]:
    """Every upload URN the task's own inputs name (the file, a mail's attachments)."""
    if isinstance(inputs, str):
        return {inputs} if inputs.startswith("jeeves:upload:") else set()
    values = inputs.values() if isinstance(inputs, dict) else inputs
    if not isinstance(inputs, dict | list):
        return set()
    return {urn for value in values for urn in _files(value)}


def _archive(urn, task: Task, run: SkillRun) -> bool:
    if not isinstance(urn, str):
        return False
    context.ensure_indexed(urn)  # a skill picked at the upload may be faster than the index job
    fields = fields_of(run.result)
    private = isinstance(run.result, dict) and run.result.get("private") is True
    source = context.archive_source(
        urn,
        title=title_of(fields, filename=_filename(urn)),
        fields=fields,
        run_urn=str(run.urn),
        labels=(*([PRIVATE_CONTEXT] if private else []), *context.ARCHIVE_CONTEXTS),
    )
    if source is None:
        return False
    audit.record(
        action="context.upload_archived",
        on_behalf_of=task.on_behalf_of,
        object_urn=urn,
        skill=f"skill:{run.skill}",
        details={"run": str(run.urn), "kind": fields["kind"]},
    )
    return True
