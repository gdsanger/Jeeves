# ADR 0002: Background jobs with django-q2, no cron

- Status: Accepted
- Date: 2026-12-12

## Context

Cron jobs proved a hindrance in earlier projects; jobs must be visible and controllable from the app.

## Decision

All scheduled and background work runs on django-q2 with the Django ORM broker. LLM jobs pass their own timeout. Nesting rule: HTTP timeout x attempts < task timeout < Q_CLUSTER['retry'], guarded by a contract test. A job that times out must set a terminal error state.

## Consequences

Long agent runs (> 1 h) may need a dedicated worker later; revisit then.
