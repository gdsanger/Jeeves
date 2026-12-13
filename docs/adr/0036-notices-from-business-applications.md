# ADR 0036: Notices from business applications

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0005, ADR 0018, ADR 0026, ADR 0027

## Context

Some things that wait for Christian live in a business application, not in Jeeves: in Agira's
Agent Queue a review "passed with hints" needs his confirmation, and a finished run waits for
its PR to be merged. He wants Jeeves to point these out under "Braucht dich". Jeeves must not
act on them: confirming and merging stay his clicks in Agira and on GitHub. Agira may be replaced
by Jeeves in the medium term, so the integration has to stay small.

## Decision

- New model `Notice` (orchestration): source, key (unique per source), title, reason, detail, a
  main link and further links, first/last seen, `resolved_at`. A notice is a pointer, never a
  task, a proposal or an action.
- Watches are declared in code (`jeeves.orchestration.notices.WATCHES`): source, connection slug,
  tool name and a pure parser. The first watch reads Agira's `list_agent_queue_attention`
  (columns "Überprüfen" and "Merge fehlt") through connection `agira`.
- Schedule `jeeves:notices` every 5 minutes. Each watch calls its tool through the tool gate
  (`call_tool`) **only if the tool is classified as read**; a missing or disabled connection,
  an unclassified tool or a write tool is skipped without a call. No model call.
- A successful answer is the truth: listed entries are opened or updated, notices it no longer
  lists are resolved. A failed call, an error result or a non-empty answer without one readable
  entry changes nothing.
- Only http(s) links are kept; titles and texts are data and rendered escaped.
- Open notices count towards "Braucht dich" (dashboard core state and counter) and are listed on
  the dashboard and in the inbox. Audit: one entry per poll that opened or resolved something
  (counts only).

Not chosen: reading GitHub PRs directly, because the "Überprüfen" state exists only in Agira;
a skill or agent, because nothing needs judgement; turning notices into proposals, because an
approval in Jeeves would suggest that Jeeves acts.

## Also decided: secret in a named header

Agira's MCP server takes the personal token as `?token=` or header `x-agira-user-token`, not as
a bearer token. An MCP connection may set `config.token_header`; the encrypted secret is then
sent in that header instead of `Authorization: Bearer`. A token in the URL is not supported: the
URL is visible configuration, the secret must stay encrypted (ADR 0017).

## Consequences

- After deploying Agira's tool: "Werkzeuge abgleichen" on the `agira` connection and classify
  `list_agent_queue_attention` as read. Until then the watch does nothing.
- Further watches (other applications) are one entry in `WATCHES` plus a parser.
