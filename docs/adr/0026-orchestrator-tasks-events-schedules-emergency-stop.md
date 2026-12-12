# ADR 0026: Orchestrator: tasks, events, schedules, emergency stop, recovery

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0002 (django-q2, no cron jobs)

## Context

Work reaches Jeeves from the person (app, later chat and MCP), from events (mail, webhooks,
uploads) and from schedules. Every run needs a traceable origin, autonomous work needs an off
switch, and a restart must not lose or duplicate work.

## Decision

- `jeeves.orchestration.service` is the only way work starts. `run_skill` requires a `task_urn`;
  a contract test checks that only `orchestration` (and the agent runner it drives) starts runs.
- `Task`: kind (`skill`/`agent`), name, inputs, origin (`user`/`event`/`schedule`) with origin URN,
  status `queued -> running -> done | failed`, plus `held` and `cancelled`. Claiming a task locks
  the row and only moves `queued` to `running`, so a duplicate job does nothing.
- `Event`: accepted once per `(source, external_id)`. A new event starts one agent task per agent
  whose `triggers.events` lists its type. Uploads emit `upload.received`.
- Schedules are django-q schedules created by `manage.py sync_schedules`: system jobs
  (`jeeves:recover` every 5 minutes, `jeeves:expire-proposals` hourly) and one cron schedule per
  agent with `triggers.schedule`. Stale `jeeves:` schedules are removed.
- Emergency stop (`Autonomy`, one row): while paused, tasks not started by the person are held
  (at submit, at claim and before every agent step) and category A proposals stay pending instead
  of being approved by rule. Resuming queues held tasks again. Only the app switches it.
- Recovery: a task or agent run whose last sign of life (`updated_at`) is older than the Q retry
  window plus a margin is interrupted. If it may have written, it fails with
  `interrupted_after_write` and goes to a human. Otherwise it is started again, at most
  `JEEVES_TASK_MAX_ATTEMPTS` times. An agent step that finished but was not recorded is adopted,
  not run twice. Lost queued jobs are queued again.
- Jobs are queued in `transaction.on_commit`, with `timeout=LLM_TASK_TIMEOUT_MAX`.

## Alternatives

- Not a separate workflow engine (Celery canvas, Temporal), because the state machine is small and
  django-q2 is already the only job system.
- Not stopping running jobs on emergency stop, because cutting a job mid-write is worse than letting
  the current step finish; the next step is held.

## Consequences

The control room (Leitstand) shows tasks, agent steps and the emergency stop. Chat and MCP
requests will create user tasks the same way.
