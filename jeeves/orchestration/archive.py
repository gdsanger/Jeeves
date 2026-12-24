"""Archiving private uploads (ADR 0061).

A private invoice, receipt or letter (to Christian as a private person, not to Perculasoft) has
no business application to go to. A person's click on the upload suggestion "Privat archivieren"
starts the archive skill (``JEEVES_ARCHIVE_SKILL``). It writes nothing and only returns the kind,
issuer, date, amount and reference it reads. ``apply_archive`` (code) then archives the upload
in the context: a neutral title built here, the labels ``privat`` and ``aufbewahren`` and the
fields, through ``jeeves.context``. The file itself stays in the storage where it already is
(content-addressed, ADR 0024); nothing leaves Jeeves.

The title is built by code from the fields, never taken from the model, and holds nothing but
kind, issuer and date, because it shows in lists and on the dashboard. An unclear result is a
proposal like any other; it offers the other upload skills ("Stattdessen", ADR 0052).
"""

from __future__ import annotations

from datetime import date

from django.conf import settings

from jeeves.agents.models import AgentRun
from jeeves.audit import service as audit
from jeeves.context import service as context
from jeeves.core.urn import URN
from jeeves.skills.models import SkillRun

from .models import Task

KIND_LABELS = {
    "rechnung": "Private Rechnung",
    "beleg": "Privater Beleg",
    "gutschrift": "Private Gutschrift",
    "mahnung": "Private Mahnung",
    "vertrag": "Privater Vertrag",
    "bescheid": "Privater Bescheid",
    "sonstiges": "Privates Dokument",
}
BUSINESS_KIND_LABELS = {
    "rechnung": "Rechnung",
    "beleg": "Beleg",
    "gutschrift": "Gutschrift",
    "mahnung": "Mahnung",
    "vertrag": "Vertrag",
    "bescheid": "Bescheid",
    "sonstiges": "Dokument",
}
BUSINESS_CONTEXTS = ("aufbewahren",)
FIELD_LIMITS = {"issuer": 120, "amount": 40, "reference": 60}


def is_business(name: str) -> bool:
    """Whether ``name`` is the business archive skill (labels and title differ from private)."""
    skill = settings.JEEVES_ARCHIVE_BUSINESS_SKILL
    return bool(skill) and name == skill


def followup_for(name: str) -> str:
    """The follow-up a skill task needs; ``service.submit`` sets it for every way to start."""
    skills = {settings.JEEVES_ARCHIVE_SKILL, settings.JEEVES_ARCHIVE_BUSINESS_SKILL} - {""}
    return Task.Followup.ARCHIVE_UPLOAD if name in skills else ""


def _text(value, limit: int) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _date(value) -> str:
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) else ""
    except ValueError:
        return ""


def fields_of(result) -> dict | None:
    """The archive fields of a skill result, cleaned; ``None`` without an issuer."""
    if not isinstance(result, dict):
        return None
    kind = result.get("kind") if result.get("kind") in KIND_LABELS else "sonstiges"
    fields = {"kind": kind, "document_date": _date(result.get("document_date"))}
    fields.update({key: _text(result.get(key), limit) for key, limit in FIELD_LIMITS.items()})
    return fields if fields["issuer"] else None


def title_of(fields: dict, *, business: bool = False) -> str:
    """ "Private Rechnung · Labor Becker · 03.12.2026" (business: "Bescheid · Finanzamt
    Landshut · 03.12.2026"): kind, issuer and date, nothing else, no reference or tax number."""
    labels = BUSINESS_KIND_LABELS if business else KIND_LABELS
    parts = [labels.get(fields.get("kind"), labels["sonstiges"]), fields["issuer"]]
    if fields.get("document_date"):
        parts.append(date.fromisoformat(fields["document_date"]).strftime("%d.%m.%Y"))
    return " · ".join(parts)


def apply_archive(task: Task, run) -> bool:
    """Archive the task's upload with the fields the skill returned (code writes)."""
    if run is None or run.status != SkillRun.Status.OK:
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
            or (step.get("state"), step.get("status")) != ("done", SkillRun.Status.OK)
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


def _files(inputs) -> set[str]:
    """Every upload URN the task's own inputs name (the file, a mail's attachments)."""
    if isinstance(inputs, str):
        return {inputs} if inputs.startswith("jeeves:upload:") else set()
    values = inputs.values() if isinstance(inputs, dict) else inputs
    if not isinstance(inputs, dict | list):
        return set()
    return {urn for value in values for urn in _files(value)}


def _archive(urn, task: Task, run: SkillRun) -> bool:
    fields = fields_of(run.result)
    if not isinstance(urn, str) or fields is None:
        return False
    context.ensure_indexed(urn)  # a skill picked at the upload may be faster than the index job
    business = is_business(run.skill)
    source = context.archive_source(
        urn,
        title=title_of(fields, business=business),
        fields=fields,
        run_urn=str(run.urn),
        labels=BUSINESS_CONTEXTS if business else context.ARCHIVE_CONTEXTS,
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
