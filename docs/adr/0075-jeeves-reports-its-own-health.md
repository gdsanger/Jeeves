# ADR 0075: Jeeves reports its own health

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0036, ADR 0044, ADR 0070

## Context

On 14.12. the ISARtec instance stopped embedding: the scheduled reindex (`jeeves:reindex`) hit
a failing embedding host, kept the text for keyword search as designed and returned without a
trace. The same day a send failed on the daily write limit of its connection (ADR 0018) with
no hint before the click. Both were found by chance. Jeeves knew enough in both cases; it just
said nothing. A failed pull deployment on the second instance was visible only in
`journalctl` (ADR 0070).

## Decision

- One building block, `jeeves.orchestration.health`, checks Jeeves itself on the schedule
  `jeeves:health` (every 10 minutes): embedding host and index backlog, mail sync per mailbox,
  OAuth logins (`needs_login`), daily write limit per connection, monthly AI budget, Outline
  sync, every wanted schedule (missing, late, failing jobs in the last two hours) and, where
  the pull deployment's state files are mounted, failed, paused or stalled updates.
- Code decides from counts, timestamps, error codes and state files; no model. Each result is
  one `HealthCheck` row (`ok`, `warn`, `error`) with label, reason and detail built by code,
  metadata only. A page view reads the rows and never probes a host.
- An error becomes a notice of the internal source `health` under "Braucht dich", with a link
  to the page where it is fixed. It is raised after two runs in a row, so a single network
  hiccup stays quiet; deterministic findings (limit reached, login expired, schedule missing,
  deployment failed, budget spent) are raised at once. Warnings show only in the control room
  (Leitstand → Gesundheit), the "Systeme" card and the header chip. A notice goes when its
  check is fine again or no longer reported; a dismissed one stays dismissed until then.
- Checks only look. The single call besides reading is one short embedding probe while chunks
  wait for vectors: the harmless retry of what the index job does anyway. Nothing is
  restarted, reset, re-queued, raised or switched by a check.
- A dead worker cannot report itself, so the dashboard judges the checks' own age at display
  time: three intervals without a run show "Kern: Störung" and "Prüfungen laufen nicht".
- Every change of state is logged (key and reason) and audited
  (`orchestration.health_changed`). The embedding path logs why it failed instead of only
  returning `None`.
- Before approval, a proposal whose connection has used up its daily write limit says so on
  its page; the limit is still never raised by code (ADR 0073).
- The pull deployment writes `last-pull` on every run; `deploy/compose.yaml` mounts the state
  folder read-only as `/run/jeeves/deploy-state`. An instance deployed by push has no state
  files and reports no deployment check.

## Alternatives

- Probing hosts on page view: not chosen; a slow host would slow the dashboard, and the
  calendar and notices already follow "the worker reads, the page shows" (ADR 0036, 0049).
- An external monitor (Uptime Kuma, healthchecks.io): not chosen for now; it sees only HTTP
  and would not know about write limits, logins or the index backlog. It could later watch a
  status endpoint fed by the same rows.
- Notices for warnings too: not chosen; "Braucht dich" would fill with things that need no
  action yet.
- Automatic repair (re-queue failed jobs, reset a delta link, raise a limit): not chosen; each
  of these is a decision with a cost or a risk, and agents that wrote are never restarted
  (ADR 0025).
- Sentry for these states: not chosen; Sentry reports exceptions, while most findings here
  are states without an exception (a late schedule, a used-up limit).

## Consequences

- A new schedule and a new model (`HealthCheck`, migration `orchestration 0017`).
- Thresholds are settings (`JEEVES_HEALTH_*`); the defaults fit both instances.
- While chunks wait, one embedding call is booked per run (local model, priced at zero).
- `manage.py check_health` runs the checks at once and prints them, for diagnosis on a box.
