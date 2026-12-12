# ADR 0013: Rules as data, AI provider chosen in the skill

- Status: Accepted
- Date: 2026-12-12

## Context

Guardrails must be maintainable and testable; model choice must stay flexible.

## Decision

Rules are data with a fixed schema, evaluated by tested code; free text is context for agents only, never the basis for approvals or targets. Provider and model are set in the skill; a thin own gateway with one adapter per provider; no LiteLLM for now. No hard data classification and no routing by data class.

## Consequences

Approval decisions are deterministic; switching models is a skill change.
