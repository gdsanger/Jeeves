"""Archiving private uploads (ADR 0060).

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

from jeeves.audit import service as audit
from jeeves.context import service as context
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
FIELD_LIMITS = {"issuer": 120, "amount": 40, "reference": 60}


def followup_for(name: str) -> str:
    """The follow-up a skill task needs when a person starts it from a suggestion."""
    archive_skill = settings.JEEVES_ARCHIVE_SKILL
    return Task.Followup.ARCHIVE_UPLOAD if archive_skill and name == archive_skill else ""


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


def title_of(fields: dict) -> str:
    """ "Private Rechnung · Labor Becker · 03.12.2026": kind, issuer and date, nothing else."""
    parts = [KIND_LABELS.get(fields.get("kind"), KIND_LABELS["sonstiges"]), fields["issuer"]]
    if fields.get("document_date"):
        parts.append(date.fromisoformat(fields["document_date"]).strftime("%d.%m.%Y"))
    return " · ".join(parts)


def apply_archive(task: Task, run) -> bool:
    """Archive the task's upload with the fields the skill returned (code writes)."""
    if run is None or run.status != SkillRun.Status.OK:
        return False
    urn = (task.inputs or {}).get("upload_urn") or task.origin_urn
    fields = fields_of(run.result)
    if not isinstance(urn, str) or fields is None:
        return False
    source = context.archive_source(
        urn, title=title_of(fields), fields=fields, run_urn=str(run.urn)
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
