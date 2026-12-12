# ADR 0010: Embeddings: BGE-M3 on pgvector

- Status: Accepted
- Date: 2026-12-12

## Context

The context layer needs semantic search.

## Decision

pgvector in the same PostgreSQL; embedding model BGE-M3 (1024 dimensions, multilingual). Embeddings carry model and version; a model change means a full re-index, which is the supported migration path.

## Consequences

Same model as Findus; no separate vector service and no outbox.
