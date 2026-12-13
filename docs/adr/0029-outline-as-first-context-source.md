# ADR 0029: Outline as the first context source

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0017, ADR 0028

## Context

Outline is layer 3 (context): concepts, decisions and documentation live there. Jeeves should
find them, but never change them.

## Decision

- New connection kind `outline`: config `url` (https only), optional `collections` (ids) and
  `contexts` (labels given to every document); the API token is the encrypted secret.
- Outline's API is POST-only, so read-only cannot be enforced by HTTP verb. `OutlineClient`
  sends requests only to an allow-list of reading endpoints (`auth.info`, `collections.list`,
  `documents.list`, `documents.info`); anything else is refused before a request leaves Jeeves.
- Sync is incremental: documents sorted by `updatedAt` descending, indexed until the stored
  cursor is reached (`SyncState` per connection). A full pass runs on the first sync and then
  every `JEEVES_OUTLINE_FULL_SYNC_HOURS` (24); it removes sources whose document is gone,
  archived or outside the configured collections.
- URN `outline:document:<id>`; metadata holds connection, collection, link and `updatedAt`.
- Sync stores chunks for keyword search only (`embed=False`); embeddings follow through the
  reindex job, which now runs every 10 minutes and stops after a time budget
  (`JEEVES_REINDEX_BUDGET_SECONDS`, 60), well inside the short cluster timeout of scheduled jobs.
- Schedule `jeeves:sync-sources` every 15 minutes. Every sync is audited (counts and error type
  only). The "Kontext" page shows the sync state.

## Amendment (2026-12-13)

- Reindexing works chunk batch by chunk batch (8 chunks), each batch committed on its own, so a
  large document can never block the queue when a job is cut off.
- Embedding requests have their own HTTP timeout (`JEEVES_EMBEDDINGS_HTTP_TIMEOUT`, 45 s); budget
  plus one batch stays below the cluster timeout (contract test).
- `manage.py reindex_context` checks the host and embeds everything pending at once.

## Consequences

- A document is searchable by keywords within 15 minutes and by meaning shortly after.
- Deletions are noticed only by the daily full pass.
- Further sources (KiGis, MoneyPlan, mail) reuse `SyncState` and `index_text`.
