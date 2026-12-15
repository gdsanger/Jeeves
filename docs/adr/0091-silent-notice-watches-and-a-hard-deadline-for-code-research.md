# ADR 0091: Silent notice watches are reported; code research has a hard deadline

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0036, ADR 0057, ADR 0081

## Context

On 15.12. the ISARtec instance showed no Sentry errors although every schedule ran on time.
The Sentry connection had the identifier `Sentry`; the watch looks for `sentry`, found no
connection and skipped the source without a word, as it does for a source that is not set
up at all. The health check (ADR 0081) saw nothing wrong: it checks schedules, not what a
watch does inside its run.

The same afternoon a code research stood at "Läuft" for about 40 minutes until the recovery
marked it `interrupted`, although its session has a 20 minute deadline. The deadline was an
`asyncio.wait_for`; the Agent SDK's shielded `close()` escalates terminate/kill on its CLI
only for a cancellation that comes from anyio, so a raw asyncio cancellation can leave the
job waiting on a CLI that never ends.

## Decision

- `health.check_watches` reports a notice watch that would silently do nothing: a
  connection whose identifier differs only in case is an error at once; an active
  connection whose tool is not classified as read is a warning; a call to the watch's tool
  that failed last is an error (from the second run); no call for
  `JEEVES_HEALTH_WATCH_STALE_MINUTES` is a warning. A watch without a connection of its name
  stays silent: that source is not used on the instance. The check only reads the tool
  catalogue and the invocation ledger.
- Connection identifiers are lower case (validator on `Connection.slug`); existing rows are
  not rewritten, the health check names them.
- The code research session runs under an anyio deadline in a thread of its own. If it has
  not returned `JEEVES_CODE_RESEARCH_KILL_GRACE` seconds after the deadline, the SDK's CLI
  processes are killed and the job ends as `timeout`, booked at the cap as before. Clone,
  history, session and grace together stay below `LLM_TASK_TIMEOUT_MAX` (contract test).

## Consequences

- A misnamed or unclassified watch shows under Leitstand → Gesundheit instead of nowhere.
- A stuck research ends by itself with `timeout` and no longer waits for the recovery.
- Not done: a parse failure of a watch's answer ("no readable entry") still only logs; the
  call itself succeeded, so the ledger cannot tell.
