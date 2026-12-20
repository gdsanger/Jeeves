# ADR 0121: The day plan is built by code from real availability

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0042, ADR 0049, ADR 0055, ADR 0113, ADR 0119
- Issue: #127 (J12)

## Context

"Heute & morgen" lists appointments and due todos side by side, but nothing says what fits
into the free time of the day. A plan is only useful if it is honest: a 90-minute task does
not fit into two 45-minute gaps, a meeting in a second calendar is busy time, and a plan from
an outdated calendar gives wrong times.

## Decision

- **Only `jeeves.orchestration.day_plan` builds a plan**, by code, no model, from local
  snapshots: `CalendarEvent` (ADR 0049), the person's open todos and `DayPlanSettings`
  (working hours, workdays, buffer, focus periods, smallest piece). A page view never calls a
  calendar; calendars stay read-only.
- **Planning fields on `Todo`**, set only by the person (never by a qualification): estimate
  in minutes, earliest start, "blocked by" and "may be split". A todo without an estimate is
  listed as "Dauer fehlt", never planned with a guessed duration.
- **Busy time:** appointments shown as busy, tentative, out of office or unknown, widened by
  the buffer and merged across calendars. All-day appointments block only when shown as busy
  or out of office. All arithmetic runs in UTC, so a daylight saving day has its real length.
- **Order:** an open promise of the person's (ADR 0119) first, then due date, then priority.
  Each planned item says why it was chosen; what does not fit is listed with the reason.
- **Fitting:** a todo takes the first gap that holds it whole, focus periods first. Only an
  explicitly splittable todo is spread over gaps, in pieces of at least the smallest piece.
- **Priorities:** up to three. A block the person fixes ("Festlegen") is stored as
  `DayPlanPin`, planned around on every recalculation and changed or removed only by the
  person; a later appointment on it is flagged, not moved.
- **Stale availability:** if any calendar is not fresh (ADR 0113) or none is set up, the plan
  shows priorities with a warning and no times (the person's fixed blocks stay).
- The morning briefing lists the priorities (ADR 0080), with times only when fresh.

## Consequences

- Nothing is written to a calendar; a block is a note in Jeeves, not an appointment.
- Without estimates the plan stays empty by design; the "Dauer fehlt" list asks for them.
- Rejected: letting a model pick the order or estimate durations (not reproducible, and a
  guessed duration makes a plan look precise when it is not).
