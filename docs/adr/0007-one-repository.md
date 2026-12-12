# ADR 0007: One repository

- Status: Accepted
- Date: 2026-12-12

## Context

Core and app could be split.

## Decision

One repository `gdsanger/Jeeves`, one Django project, one Django app per building block, dependency direction checked by import-linter.

## Consequences

Simple releases; boundaries are enforced by contract instead of by repository split.
