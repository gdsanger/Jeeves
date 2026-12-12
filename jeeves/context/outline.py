"""Outline as a context source (ADR 0029).

Read-only and incremental: documents updated after the stored cursor are indexed through
``service.index_text``. A full pass (first run, or once a day) also removes sources whose
document no longer exists, is archived or left the configured collections. Called only by
``service.sync_sources``.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from jeeves.audit import service as audit
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import Connection
from jeeves.connections.outline import OutlineClient, OutlineError
from jeeves.core.principal import principal

from . import service
from .models import Source, SyncState

KIND = "outline"


def urn_for(document_id: str) -> str:
    return f"outline:document:{document_id}"


def sync(connection: Connection, *, full: bool = False, client: OutlineClient | None = None):
    state, _ = SyncState.objects.get_or_create(connection=connection)
    now = timezone.now()
    full = (
        full
        or state.cursor is None
        or state.last_full_at is None
        or state.last_full_at < now - timedelta(hours=settings.JEEVES_OUTLINE_FULL_SYNC_HOURS)
    )
    config = connection.config or {}
    contexts = [str(c) for c in config.get("contexts", [])]
    collections = [str(c) for c in config.get("collections", [])] or [""]
    seen: set[str] = set()
    indexed = 0
    newest = state.cursor
    try:
        client = client or OutlineClient(connection)
        for collection_id in collections:
            for doc in client.documents(collection_id=collection_id):
                updated = parse_datetime(str(doc.get("updatedAt") or ""))
                urn = urn_for(doc["id"])
                seen.add(urn)
                if not full and state.cursor and updated and updated <= state.cursor:
                    break
                text = doc.get("text")
                if text is None:
                    text = client.document_text(doc["id"])
                service.index_text(
                    urn,
                    kind=KIND,
                    title=str(doc.get("title") or ""),
                    text=str(text),
                    contexts=contexts,
                    metadata={
                        "connection": connection.slug,
                        "collection_id": str(doc.get("collectionId") or ""),
                        "url": client.base_url + str(doc.get("url") or ""),
                        "updated_at": str(doc.get("updatedAt") or ""),
                    },
                    embed=False,
                )
                indexed += 1
                if updated and (newest is None or updated > newest):
                    newest = updated
    except OutlineError as exc:
        state.error_type = exc.reason
        state.last_sync_at = now
        state.save()
        audit.record(
            action="context.outline_synced",
            on_behalf_of=principal(),
            outcome=AuditEntry.Outcome.FAILED,
            object_urn=connection.urn,
            details={"full": full, "error_type": exc.reason, "status": exc.status},
        )
        return state

    removed = 0
    if full:
        stale = Source.objects.filter(kind=KIND, metadata__connection=connection.slug).exclude(
            urn__in=seen
        )
        removed, _ = stale.delete()
        state.last_full_at = now
    state.cursor = newest
    state.last_sync_at = now
    state.error_type = ""
    state.documents = Source.objects.filter(kind=KIND, metadata__connection=connection.slug).count()
    state.save()
    audit.record(
        action="context.outline_synced",
        on_behalf_of=principal(),
        object_urn=connection.urn,
        details={"full": full, "indexed": indexed, "removed": removed},
    )
    return state
