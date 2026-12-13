# ADR 0053: Agira tile with running jobs, open issues and recently closed ones

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0036, ADR 0046

## Context

Christian wants to see on the dashboard what is going on in Agira: the Agent Queue jobs that are
running or waiting to run, the issues that are not closed, and, less important, what was closed
in the last seven days. Jobs that wait for a human ("Überprüfen", "Merge fehlt") already reach
"Braucht dich" through the `agira-queue` watch (ADR 0036). Agira's MCP server had no compact read
tool for the rest: `list_open_items` returns every field including descriptions and lacks project
name and link, and there was nothing for running jobs or recently closed issues. Agira PR #815 adds
`list_items_overview` and `list_agent_queue_active`.

## Decision

- Three more board watches (`needs_you=False`, ADR 0046) on connection `agira`, schedule
  `jeeves:notices` (every 5 minutes, only tools classified as read, no model):
  - `agira-jobs`: `list_agent_queue_active`, one notice per job id (board columns Queued and
    Running; blocked, orchestrating and waiting for quota included).
  - `agira-items`: `list_items_overview` with `state=open`, one notice per item id.
  - `agira-closed`: `list_items_overview` with `state=closed`, `days=7`.
  Arguments are built by code; one page of 200, and while Agira says `truncated` nothing unseen
  is resolved.
- `agira-queue` stays a "Braucht dich" watch. The tile only counts its open notices ("brauchen
  dich") and does not list them a second time.
- The tile (`dashboard.agira`, `web:live_agira`, refresh every 60 s) shows, in this order:
  counts (running, queued, need you), the jobs (running first, then by age), the open issues
  that are moving or new (Working, Clarification, Integrated, Ready for Release, Inbox; newest
  change first)
  with a count per status for all open ones, and a compact list of the five most recently
  closed. It sits in the right column between "Systeme" and the KiGis tile.

Not chosen: `list_open_items` from Jeeves, because its payload grows with every description and is
read every five minutes; listing Implemented and Backlog items, because they are the pile, not what
is going on (they are counted); jobs waiting for a human in the tile, because they would appear twice.

## Consequences

- Needs Agira PR #815 deployed (Agira MCP server restarted).
- Setup: on connection `agira`, "Werkzeuge abgleichen", classify `list_items_overview` and
  `list_agent_queue_active` as read.
- The tile counts as set up only when its own three watches are ready; a ready `agira-queue`
  watch says nothing about them. Until then it names the tools still to classify.
- Writes to Agira are not part of this.
