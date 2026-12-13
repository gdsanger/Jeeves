# ADR 0038: Error reporting with Sentry

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0002, ADR 0031

## Context

Jeeves runs unattended on the Linux box (web and django-q2 worker). Errors only show in the
container logs, which nobody reads until something visibly breaks. Sentry is the planned error
tracker for the whole environment (architecture, layer 4). Jeeves handles mail bodies, prompts,
model results and file text; the audit rule "metadata only" applies to logs and therefore also
to error reports.

## Decision

- `sentry-sdk` (3.x) is initialised in the settings (`config/sentry.py`), so web and worker both
  report. Without `SENTRY_DSN` nothing is initialised. The DSN lives only in
  `/etc/jeeves/jeeves.env`, never in the repository.
- Data collection is switched off per category, explicitly: no user info, cookies, request
  headers, request or response bodies, query strings, database query parameters, queue
  payloads, generative-AI or MCP inputs and outputs, and no stack frame variables. sentry-sdk 3
  collects all of these by default, so omitting the option would send prompts and results.
- `before_send` strips request data, user and frame variables again (defence in depth against
  new SDK defaults); `before_breadcrumb` drops HTTP and subprocess breadcrumbs, whose URLs
  carry mailbox addresses and delta tokens.
- Tracing is off by default (`SENTRY_TRACES_SAMPLE_RATE=0`): spans carry outgoing URLs.
- Release is the deployed git revision (`JEEVES_REVISION`), environment `SENTRY_ENVIRONMENT`.
- Failed django-q2 tasks reach Sentry through the ERROR log line of django-q's monitor (default
  logging integration). They are grouped by task function, since the task name is random.

Not chosen: django-q2's `error_reporter` plugin, because it needs an installed entry-point
package and Jeeves is not installed as a package; wrapping every task, because it would touch
every building block for an operational concern.

## Consequences

- Exception messages and source lines still reach Sentry. Code must not put mail text, prompts
  or results into exception messages (the same rule as for logs).
- Turning on tracing is a conscious decision and needs a look at span data first.
