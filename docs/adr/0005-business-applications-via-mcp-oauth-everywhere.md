# ADR 0005: Business applications via MCP, OAuth everywhere

- Status: Accepted
- Date: 2026-12-12

## Context

Agira, KiGis, MoneyPlan and others already contain the business logic.

## Decision

In the first step Jeeves connects to them through their MCP servers and uses their business logic. Authentication is OAuth everywhere; applications that cannot do it yet (Agira, Findus) are adapted. Jeeves acts as a service account with the principal recorded.

## Consequences

No duplicated business logic; tools are imported into a catalogue and blocked until classified.
