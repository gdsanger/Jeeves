# ADR 0017: Connection secrets encrypted with Fernet

- Status: Accepted
- Date: 2026-12-12

## Context

Connections need secrets (client secrets, bearer tokens). They must not be readable from a database dump.

## Decision

Secrets are encrypted with Fernet (`jeeves.core.crypto`), keys from `JEEVES_ENCRYPTION_KEYS` (first key encrypts, all decrypt, for rotation). Secrets are write-only in the UI: never shown again after saving. Non-secret settings (URL, tenant id, client id) live in `Connection.config`.

## Consequences

Losing the key means re-entering all secrets. The key must be backed up separately from the database.
