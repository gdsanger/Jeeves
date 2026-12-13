# ADR 0046: KiGis tile with open invoices and KiGis tasks

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0036, ADR 0042

## Context

Christian wants to see on the dashboard what is pending in KiGis: outgoing invoices that wait
for payment (overdue ones stand out) and what there is to do. KiGis already answers both through
its MCP server with read tools (`belege_suchen`, `aufgaben_suchen`, classification L). Tasks are
meant to move into Jeeves (ADR 0042), so KiGis tasks are a signal to look at, not something
Jeeves manages. An invoice that waits for payment waits for the customer, not for Christian, so
it does not belong under "Braucht dich".

## Decision

- Two more watches in `jeeves.orchestration.notices.WATCHES` on connection `kigis`, same
  mechanism as ADR 0036 (schedule `jeeves:notices`, every 5 minutes, only tools classified as
  read, no model, a failed call changes nothing):
  - `kigis-invoices`: `belege_suchen` with `offen=true` (finalised invoices and corrections
    without full payment, part-paid included), one notice per document id.
  - `kigis-tasks`: `aufgaben_suchen` with `zugewiesen=ich` (open, in progress, waiting), one
    notice per task id. `config.kigis_tasks_assigned` on the connection may change the filter;
    an empty value lists all open tasks of the tenant.
- They are **board watches** (`Watch.needs_you=False`): their notices feed the KiGis tile and are
  excluded from `open_notices`, so they never count towards "Braucht dich" or the core state.
- Arguments are built by code. One page of 100; while the answer names a next page
  (`naechster_cursor`), notices it did not list are kept instead of resolved.
- **Overdue is decided when the tile is shown**, from the stored due date against
  `timezone.localdate()` (`dashboard.kigis`), not from KiGis' `ueberfaellig` flag in the last
  snapshot. Overdue first, then by due date.
- Amounts are stored as decimal strings in `Notice.data` and summed as `Decimal`.
- Links are built by code from validated ids: `config.web_url` of the connection, else the
  origin of its MCP URL; tasks open `/aufgaben/<T-nnnn>/`, invoices KiGis' admin page of the
  document. Without a safe http(s) base there is no link.
- The tile refreshes itself every 60 seconds over HTMX (`web:live_kigis`); the data changes at
  most every 5 minutes.

Not chosen: `kontext_abrufen` for counts only, because the tile should name the invoices and
the tasks; overdue invoices under "Braucht dich", because the action (a reminder) is a decision
in KiGis and would fill the card with things that wait for customers; a separate snapshot model,
because notices already bring the lifecycle (opened, updated, resolved when gone) and audit.

## Consequences

- Setup: connection slug `kigis` (exists), "Werkzeuge abgleichen", classify `belege_suchen` and
  `aufgaben_suchen` as read. Optional `config.web_url` if the web app has another host than the
  MCP server.
- Writing to KiGis (payment reminders, task status) is not part of this; it would come as skills
  with declared actions and approval like every write.
