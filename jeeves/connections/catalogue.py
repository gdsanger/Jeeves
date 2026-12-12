"""Tool catalogue: sync offered tools, classify them (ADR 0018).

A tool that is new or whose name, description or schema changed is ``unclassified`` and cannot
be called. Only a person classifies, in the app.
"""

from __future__ import annotations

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
            )
            report.new.append(spec.name)
            continue
        tool.last_seen_at = now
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
