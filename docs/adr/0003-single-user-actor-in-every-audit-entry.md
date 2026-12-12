# ADR 0003: Single user, actor in every audit entry

- Status: Accepted
- Date: 2026-12-12

## Context

Jeeves is used by Christian alone for now; others might join later.

## Decision

No roles or permissions now. Every audit entry, approval and task records who triggered or approved it; autonomous runs are recorded as 'Jeeves on behalf of <user>'.

## Consequences

History stays attributable if a second user is ever added, without data migration.
