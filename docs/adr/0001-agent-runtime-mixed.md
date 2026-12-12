# ADR 0001: Agent runtime: mixed

- Status: Accepted
- Date: 2026-12-12

## Context

Jeeves needs agents for general tasks and for code work.

## Decision

Use the Claude Agent SDK for general agents and Claude Code (headless) for code work. Jeeves manages definitions and runs; it does not build its own agent runtime.

## Consequences

Two runtimes to integrate; each used where it is strongest.
