# ADR 0011: Hosting: always-on Linux box, no local models

- Status: Accepted
- Date: 2026-12-12

## Context

Webhooks and schedules must run when the Mac is closed.

## Decision

The core runs on a Linux machine. No local Ollama/Qwen ecosystem; classification via Claude is cheap enough.

## Consequences

Single runtime location; local models can be added as a provider later if ever needed.
