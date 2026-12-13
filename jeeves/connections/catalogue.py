"""Tool catalogue: sync offered tools, classify them (ADR 0018, ADR 0036).

A tool that is new or whose name, description or schema changed is ``unclassified`` and cannot
be called. Only a person classifies, in the app.

``suggest_classification`` derives a *suggestion* from the server's MCP annotations or, without
them, from the tool name. A suggestion never classifies anything: it only preselects in the app,
and ``classify_tools`` runs only for tools a person ticked, with the fingerprint they saw.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from jeeves.audit import service as audit

from .models import Connection, Tool, schema_hash


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str = ""
    input_schema: dict = field(default_factory=dict)
    # MCP annotations (readOnlyHint, destructiveHint, ...). Not part of the fingerprint: the model
    # does not read them, and they only feed the suggestion, never the classification.
    annotations: dict = field(default_factory=dict)


@dataclass
class SyncReport:
    new: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: int = 0


@transaction.atomic
def sync_tools(connection: Connection, specs: Iterable[ToolSpec], *, on_behalf_of) -> SyncReport:
    now = timezone.now()
    report = SyncReport()
    existing = {t.name: t for t in connection.tools.select_for_update()}
    seen: set[str] = set()
    for spec in specs:
        seen.add(spec.name)
        digest = schema_hash(spec.name, spec.description, spec.input_schema)
        tool = existing.get(spec.name)
        if tool is None:
            Tool.objects.create(
                connection=connection,
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_schema,
                schema_hash=digest,
                annotations=spec.annotations,
            )
            report.new.append(spec.name)
            continue
        tool.last_seen_at = now
        tool.annotations = spec.annotations
        if tool.schema_hash != digest or tool.removed_at is not None:
            tool.description = spec.description
            tool.input_schema = spec.input_schema
            tool.schema_hash = digest
            tool.classification = Tool.Classification.UNCLASSIFIED
            tool.classified_at = None
            tool.classified_by = None
            tool.removed_at = None
            report.changed.append(spec.name)
        else:
            report.unchanged += 1
        tool.save()
    for name, tool in existing.items():
        if name not in seen and tool.removed_at is None:
            tool.removed_at = now
            tool.save(update_fields=["removed_at"])
            report.removed.append(name)
    audit.record(
        action="connections.tools_synced",
        on_behalf_of=on_behalf_of,
        object_urn=connection.urn,
        details={
            "new": len(report.new),
            "changed": len(report.changed),
            "removed": len(report.removed),
            "unchanged": report.unchanged,
        },
    )
    return report


@transaction.atomic
def classify_tool(tool: Tool, classification: str, *, by_user, target_args=()) -> Tool:
    """Set the classification. Called from the app only (a person decides)."""
    if classification not in Tool.Classification.values:
        raise ValueError(f"Unknown classification {classification!r}.")
    unknown = set(target_args) - set((tool.input_schema or {}).get("properties", {}))
    if unknown:
        raise ValueError(f"Target args not in schema: {sorted(unknown)}")
    tool.classification = classification
    tool.target_args = list(target_args)
    tool.classified_at = timezone.now()
    tool.classified_by = by_user
    tool.save()
    audit.record(
        action="connections.tool_classified",
        actor_user=by_user,
        on_behalf_of=by_user,
        object_urn=tool.urn,
        details={"classification": classification, "target_args": list(target_args)},
    )
    return tool


SUGGESTED = "suggested"


@dataclass
class BulkReport:
    classified: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


@transaction.atomic
def classify_tools(seen: dict[int, str], classification: str, *, by_user) -> BulkReport:
    """Classify several tools at once, as a person ticked them in the app.

    ``seen`` maps tool id to the fingerprint the person was shown. A tool whose fingerprint has
    changed since (a sync in between), that was removed, or that no longer exists is skipped:
    nobody looked at its current form. Target arguments stay as they are.

    ``classification`` is a value of ``Tool.Classification`` or ``"suggested"``: then each tool
    gets its own suggestion, and a tool without one is skipped.
    """
    if classification != SUGGESTED and classification not in Tool.Classification.values:
        raise ValueError(f"Unknown classification {classification!r}.")
    report = BulkReport()
    tools = Tool.objects.select_for_update().select_related("connection").filter(pk__in=seen)
    found = {tool.pk: tool for tool in tools}
    for pk, digest in seen.items():
        tool = found.get(pk)
        if tool is None:
            continue
        target = suggest_classification(tool) if classification == SUGGESTED else classification
        if tool.schema_hash != digest or tool.removed_at is not None or not target:
            report.skipped.append(str(tool))
            continue
        classify_tool(tool, target, by_user=by_user, target_args=tool.target_args or [])
        report.classified.append(str(tool))
    return report


# Name patterns of tools that only read. German and English, as the business apps name them.
_READ_NAME = re.compile(
    r"(^|_)(suche|suchen|search|find|abrufen|get|auflisten|list|lesen|read|anzeigen|show|"
    r"vorschau|preview|auswertung|verlauf|history|ermitteln|fetch|describe)($|_)"
)
# A name with any of these words never gets a reading suggestion (``mail_status_setzen``).
_WRITE_NAME = re.compile(
    r"(^|_)(set|setzen|create|anlegen|erfassen|erzeugen|update|aendern|ändern|delete|loeschen|"
    r"löschen|remove|send|senden|write|schreiben|add|import|importieren|move|archivieren|"
    r"stornieren|verwerfen|festschreiben|starten|stoppen|start|stop|upload|hochladen)($|_)"
)


def suggest_classification(tool: Tool) -> str:
    """Suggested classification, or ``""`` when nothing points either way.

    MCP annotations win over the name: ``destructiveHint`` suggests ``blocked`` (unlock it when a
    skill really needs it), ``readOnlyHint`` true suggests ``read``, false suggests ``write``.
    Without annotations only a reading name suggests ``read``; nothing suggests ``write`` by name.
    """
    hints = tool.annotations or {}
    if hints.get("readOnlyHint") is True:
        return Tool.Classification.READ
    if hints.get("destructiveHint") is True:
        return Tool.Classification.BLOCKED
    if hints.get("readOnlyHint") is False:
        return Tool.Classification.WRITE
    name = tool.name.lower()
    if _READ_NAME.search(name) and not _WRITE_NAME.search(name):
        return Tool.Classification.READ
    return ""
