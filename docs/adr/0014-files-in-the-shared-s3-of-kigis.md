# ADR 0014: Files in the shared S3 of KiGis

- Status: Accepted
- Date: 2026-12-12

## Context

Uploads must be stored outside PostgreSQL.

## Decision

Jeeves uses the existing S3 storage of KiGis with its own bucket or prefix (`JEEVES_S3_*`). Files are never linked via public storage URLs; delivery goes through authenticated views. Local filesystem is the development fallback.

## Consequences

No second storage system to operate.
