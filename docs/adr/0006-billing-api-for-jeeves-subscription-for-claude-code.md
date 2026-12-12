# ADR 0006: Billing: API for Jeeves, subscription for Claude Code

- Status: Accepted
- Date: 2026-12-12

## Context

Model calls cost money; Claude Code can run on a subscription.

## Decision

Jeeves itself calls models via API keys. Agentic code work through Claude Code may use the subscription.

## Consequences

Costs of the core are measurable per run; code work stays within the subscription.
