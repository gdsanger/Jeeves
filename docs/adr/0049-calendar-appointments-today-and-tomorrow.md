# ADR 0049: Calendar appointments under "Heute & morgen"

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0019, ADR 0035, ADR 0043

## Context

The dashboard card "Heute & morgen" only listed proposals that expire. Christian wants his
appointments from both Microsoft 365 tenants there (connections `m365ca` and `m365gds`, one per
tenant, app-only Graph access), and his own due todos (ADR 0042). Reading is enough: Jeeves does
not plan or answer meetings. Later his employer's availability may arrive as free/busy only,
through an ICS link, so the calendar side must take other kinds of source.

## Decision

- **Read only.** `m365.list_events` reads `GET /users/{calendar}/calendarView` for a time
  window (recurring series expanded, answers in UTC) with a fixed field list: subject, start,
  end, all-day, cancelled, location, free/busy (`showAs`), sensitivity, web link and the online
  meeting's join link. Bodies and attendees are not read. `WRITE_ALLOW_LIST` is unchanged:
  nothing can write to a calendar; a contract test checks it.
- **A built-in read tool behind the gate**: `list_calendar_events` on every M365 connection
  (`calendar`, `start`, `days` ≤ 14; no target arguments). Like every tool it is blocked until a
  person classifies it, so the person decides per tenant whether Jeeves reads its calendars. The
  calendar sync calls it only while it is classified as *read*; skills can use it later through
  `context_sources` the same way.
- **Which calendars** is decided by the connection, not the caller: `config.calendars` (a list
  of addresses; an empty list switches calendars off), else the addresses of its active
  mailboxes. Any other address is refused before a request is made, although an application
  permission could read every calendar in the tenant.
- **Snapshot, not live calls.** `jeeves.orchestration.calendar.sync_calendars` (schedule
  `jeeves:calendar`, every 5 minutes) reads today and tomorrow (`JEEVES_CALENDAR_DAYS`) of each
  calendar and replaces its rows in `CalendarEvent`. The dashboard reads only the snapshot; a
  page view never calls Graph. No model call, no task, metadata-only audit entries when
  something changed.
- **A failed read keeps the last snapshot**; an answer with entries but none readable counts as
  failed, not as an empty calendar. A source that is no longer set up (connection disabled, tool
  not *read*, calendar no longer listed) loses its rows, and rows that ended before today go.
- **Timeouts:** one read is a token request plus at most three pages, each with its own HTTP
  timeout (`JEEVES_CALENDAR_HTTP_TIMEOUT`, 10 s). No new read starts once the run's budget
  (`JEEVES_CALENDAR_BUDGET_SECONDS`, 50 s) is spent; budget plus one read stays below the
  cluster timeout (contract test). A skipped calendar is read on the next run.
- **Extensible sources:** `CalendarEvent.source` names the origin (`m365:<slug>`). An ICS source
  would be another `Source` in the same module, storing free/busy with an empty title (shown as
  "Belegt"). Not built now.
- **The card** (`dashboard.agenda`, refreshed every 60 s over HTMX) shows per day the
  appointments (all-day first, then by start; an appointment across midnight shows "ab"/"bis"),
  the person's open todos due that day (overdue ones under today) and expiring proposals. Times
  are local (Europe/Berlin). All-day appointments keep their calendar date. Private
  appointments are shown with their subject and a "privat" mark: the dashboard is the person's
  own. Links are kept only if they are https.

Not chosen: reading Graph on every page view (slow, ties the dashboard to Graph's
availability); delegated permissions per user (Jeeves uses app-only access per tenant, ADR
0019); appointments as notices (ADR 0036; notices point at something that waits for the person
and resolve when it is gone, an appointment is neither); storing bodies or attendees (not
needed for the card, more personal data at rest).

## Consequences

- Setup per tenant: Entra app permission `Calendars.Read` (application) with admin consent;
  in Jeeves "Werkzeuge abgleichen" on the connection and classify `list_calendar_events` as
  *read*. Optional `config.calendars` if other calendars than the watched mailboxes are wanted.
- Without the permission the tool answers with a Graph error (403), the card keeps its last
  state and the connection shows yellow in "Systeme".
- Writing to calendars (accepting, proposing times) would need its own decision.
