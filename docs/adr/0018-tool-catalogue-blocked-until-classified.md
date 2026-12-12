# ADR 0018: Tool catalogue, blocked until classified, daily write limit

- Status: Accepted
- Date: 2026-12-12

## Context

MCP servers can add or change tools at any time. A changed description is enough to change what a model does with a tool.

## Decision

- Tools are synced into a catalogue with a fingerprint over name, description and input schema.
- New tools and tools whose fingerprint changed (or that reappear after removal) are `unclassified` and cannot be called. A person classifies them as `read`, `write` or `blocked`, and names the target arguments.
- Every call goes through `jeeves.connections.tools.call_tool`: connection active, tool callable, daily write limit per connection (local day, failed attempts count). Write calls are made at most once, without retries.
- Each call or refusal is recorded in `ToolInvocation` and the audit log, metadata only.
- MCP authentication starts with a bearer token from the connection secret; the OAuth flow of ADR 0005 follows.

## Consequences

After every server update somebody has to look at changed tools before they work again. That is intended.
