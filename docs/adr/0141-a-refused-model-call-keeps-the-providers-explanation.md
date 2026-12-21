# ADR 0141: A refused model call keeps the provider's explanation

- Status: Accepted
- Date: 2026-12-21
- Refines: ADR 0016

## Context

Every `sentry-to-agira` run failed with `http_400` after ADR 0140. The control room showed only
the code; the API's message, which says which part of the request it rejects, was lost in the
gateway. Finding the cause meant guessing.

## Decision

- `ProviderError.detail` carries the provider's own explanation of a refused call: for
  Anthropic the error type, message and request id from the API's error answer. It is built
  from that answer only, never from our request, and cut to 500 characters.
- The gateway stores it on the booked call (`AiCall.error_detail`). The control room shows it
  under a failed task, escaped (`gateway.error_details`, latest refused call of the run).
- The structured-output adapter drops combinators whose branches only constrain the
  surrounding object (`anyOf` of bare `required` lists) from the schema sent to the API, like
  the numeric and length keywords; code still validates the full schema.

## Consequences

- A refusal can be understood from the app, without a shell on the box.
- An API message could in rare cases quote a short fragment of the request; it stays on the
  call row, which is not the audit log, and is never written to logs or Sentry.
