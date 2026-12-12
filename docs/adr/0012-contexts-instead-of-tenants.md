# ADR 0012: Contexts instead of tenants

- Status: Accepted
- Date: 2026-12-12

## Context

Private matters, Perculasoft and subcontracting cannot be separated strictly.

## Decision

A context (e.g. `privat`, `perculasoft`, `client-x`) is a label; an object can carry several. Rules derive targets from contexts. Each context has personas (sender, signature, CI). Unclear assignment goes to the inbox with a proposal.

## Consequences

Maximum flexibility without a multi-tenant apparatus.
