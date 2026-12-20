# ADR 0113: Every watch and calendar records its reads; tiles and briefing show how fresh each one is

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0036, ADR 0046, ADR 0049, ADR 0053, ADR 0080

## Context

The KiGis and Agira tiles and the agenda showed "Stand" as the newest `last_seen_at` of the
notices or appointments they list. That says nothing when it matters: an empty calendar and a
calendar never read looked the same, a failing invoice read hid behind tasks that read fine
(one "Stand" for both), a failed read left old data on the page without a word, a worker that
had stopped left the last "Stand" standing, and a list cut at its page limit looked complete.

## Decision

- **One record per source.** `SourceSync` (one row per notice watch or per calendar; KiGis
  invoices and tasks are two watches, Agira's three tile watches are three, every calendar of
  a connection is one) holds the last attempt, the last *complete* success, the result count,
  whether the last answer was complete, a safe error code and the number of attempts in a row
  without a complete read. Written only by `jeeves.orchestration.freshness.record`, called by
  `notices.poll_watch` and `calendar.sync_calendars` after every attempt of a configured
  source. No model, never from a view.
- **Empty is a result.** A successful answer with no entries is recorded with count 0 and
  shown as "leer". A source with no row is "noch nie gelesen". The two are different states.
- **A failure keeps the snapshot.** A failed attempt (refused call, tool error, unreadable
  answer) changes only the attempt, the error code and the failure counter. Notices and
  appointments stay as they were; `last_success_at` does not move.
- **Partial is explicit and resolves nothing.** An answer with a next page (watches: the
  cursor; Graph: more pages than `EVENT_PAGES_MAX`, now reported as `truncated` by
  `list_calendar_events`) is recorded as partial: the state says so, `last_success_at` does not
  move, and neither a notice is resolved nor an appointment deleted that the answer did not
  list. A later complete read settles them.
- **Error codes are safe.** `a-z 0-9 _`, at most 40 characters (`tool_error`,
  `refused_<reason>`, `unreadable`, `collect_failed` or the connection's error type), never a
  message of the remote system.
- **Judged at display time.** `freshness.status` compares `last_success_at` with the configured
  polling interval (`JEEVES_NOTICES_INTERVAL_MINUTES`, `JEEVES_CALENDAR_INTERVAL_MINUTES`, the
  same settings the schedules use): after two missed intervals the source is *stale*. Nothing
  has to run for that, so a stopped worker shows up on the next page view. States: `never`,
  `fresh`, `partial`, `stale`, `failed` (failed with no success yet). One failed poll within
  the two intervals stays `fresh`, with the last error shown.
- **Where it shows.** Each tile lists one line per source: KiGis invoices and KiGis tasks
  separately, Agira's queue, open and closed issues, each calendar; the briefing stores the same
  rows as `freshness` and shows them in its page and plain text ("Stand der Daten"). A stale
  source, or one that failed or was partial three attempts in a row, links to the control room
  (Leitstand → Gesundheit). A briefing stored before has no `freshness` and renders as it did.
- **J01 stays.** Invoice totals per currency (ADR 0112) are untouched; freshness only adds lines.

## Consequences

- One new table, one status query per tile; no remote call from a
  view.
- A source skipped by the calendar time budget is not recorded and ages until its next read.
- Removed calendars are hidden. Watch history stays visible alongside retained board data.
- Changing a polling interval means changing the setting; schedules and freshness follow it
  together (`sync_schedules` on deploy).
