# ADR 0114: Budget reservations: parallel calls cannot spend the same remaining budget

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0016, ADR 0057, ADR 0087

## Context

The gateway checked the monthly budget by summing *booked* costs before a call and booked the
cost after it. Several workers could read the same rest, all pass, and together overspend: the
check and the booking were separated by the whole provider call. Agent SDK sessions (up to the
code research cap) and paid searches made the gap larger, a timed-out or crashed call booked
nothing or an estimate, and the month, the day and a single job had no limit of their own.

## Decision

- **Two modes**, `JEEVES_AI_BUDGET_MODE`. `observe` (default) is the guard of ADR 0016 unchanged:
  refuse when the booked month has reached the budget; no reservation is written, provider
  behaviour is identical. `strict` is opt-in.
- **Strict: reserve before the provider.** One `BudgetReservation` per call holds a conservative
  upper bound. The check of every limit and the insert of the reservation run in one short
  transaction behind a PostgreSQL advisory lock (`pg_advisory_xact_lock`), so two workers are
  serialized; the lock is gone before the network call. No row lock is held over the network, and
  strict calls must not be made inside a caller's own transaction. Limits, against booked costs
  plus held reservations: monthly budget; optional daily budget
  (`JEEVES_AI_DAILY_BUDGET_EUR`); optional limit per task across child runs, falling back to the run URN
  (`JEEVES_AI_JOB_LIMIT_EUR`); optional share of the month for background work
  (`JEEVES_AI_BACKGROUND_SHARE_PERCENT`, autonomous tasks and work inside `gateway.background()`. Unmarked work is
  interactive). A refusal is booked like today (`budget_exceeded`) with the limit as error type.
- **Quotes.** For planning a model call, every UTF-8 byte of system prompt, messages and
  schema is a token; an image counts `JEEVES_AI_IMAGE_TOKENS`, a PDF its byte size up to
  `JEEVES_AI_PDF_TOKENS_MAX`; input is priced at the dearest of input, cache-read and cache-write
  rate; all of `max_tokens` at the output rate; the dearest of every model that may answer (the
  server-side fallbacks of ADR 0016); times `1 + JEEVES_AI_MAX_RETRIES`. Agent SDK session: its
  cap. Paid search: price per request. What cannot be bounded (no price for a fallback model, no
  cap given) is refused as `unknown_bound`. The estimate (expected cost) is stored next to it for
  the control room.
- **Settle once, transactionally, idempotently.** The real cost is booked as `AiCall` rows linked
  to the reservation, and the reservation is closed, in one transaction holding the same ledger lock and then the reservation row.
  A session with several models books several rows against one reservation. A second settlement
  finds it closed and books nothing. A reservation is *released* (free) when the provider was
  provably not billed (`not_configured`, HTTP 4xx other than 408, a session that never started).
- **Ambiguous ends stay counted.** A timeout, lost connection, server error, an interrupted
  worker (including django-q's `SystemExit` timeout) or a session that ended without usage turns
  the reservation `uncertain`: a zero-cost history row is booked and the upper bound stays held. A
  reservation still `active` after `JEEVES_AI_RESERVATION_STALE_MINUTES` (more than the task
  timeout) belongs to a crashed worker and becomes `uncertain` at the next reservation, and shows
  as such at display time. **Reconciliation** is a person's action in the control room: enter
  what the provider billed (0 frees the money); it is booked once, audited, and the reservation
  becomes `reconciled`.
- **Start-period ownership.** A reservation and every call booked for it belong to the Berlin
  month and day in which the reservation started (`AiCall.period_month`/`period_day`), however
  late it settles. A settled reservation stops counting as held in the transaction that books its
  calls, so nothing is counted twice and nothing is lost over midnight or a month change. Rows
  from before this ADR (no period) count by their time stamp.
- **Alerts.** One `BudgetAlert` per month and threshold (75, 90, 100 percent of the monthly
  budget, from booked costs), unique by constraint, in both modes.
- **Control room** shows booked, reserved, uncertain and free money, estimate against actual of
  closed reservations and the month's alerts. Prompts and results are never stored.

## Consequences

- The input heuristics and the Agent SDK stop condition do not prove a maximum bill.
  For paid Anthropic and embedding operations in strict mode, set
  `JEEVES_AI_VERIFIED_CAPS_EUR` to a JSON object keyed by `provider/model/kind`
  (kinds `complete`, `structured`, `agent`, `embed`). Each value must be an independently
  verified EUR upper bound covering the entire operation including attachments, retries,
  fallbacks, currency conversion and any helper models. The gateway holds the greater of
  that amount and its calculated quote. An empty map refuses these calls in strict mode.
  A configured figure does not change the provider's own billing controls. Leave it unset
  if no defensible ceiling exists. Fixed-price search and free embeddings work separately.
- Apply migration 0006, deploy all workers in observe mode and compare the month's estimates
  with booked usage in the control room. No historical estimates are invented. Switch only
  after draining running calls, checking caps and testing the settings. Restart all workers
  together. Returning to observe mode keeps the ledger. Reconcile outstanding charges.
- Unknown costs continue to count in their original start period. The control room shows
  unresolved entries across months while only this month's holds reduce this month's balance.
- Reservations require a durable outer transaction. A caller already in an application
  transaction must move the provider call outside it before using strict mode.
