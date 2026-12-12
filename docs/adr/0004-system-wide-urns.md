# ADR 0004: System-wide URNs

- Status: Accepted
- Date: 2026-12-12

## Context

Objects live in many systems (Agira, KiGis, MoneyPlan, M365, Jeeves).

## Decision

Every entity is addressed as `<system>:<type>:<id>`, e.g. `agira:item:1475`. The scheme is also adopted by KiGis, MoneyPlan and others. Implementation: `jeeves.core.urn`.

## Consequences

Relations and audit entries can reference anything unambiguously.
