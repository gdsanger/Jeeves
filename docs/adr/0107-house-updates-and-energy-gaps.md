# ADR 0107: House updates wait on the board; missing energy months are filled in

- Status: Proposed
- Date: 2026-12-19
- Refines: ADR 0036, ADR 0080, ADR 0082, ADR 0100

## Context

Three things showed up on Christian's house page on 19.12.:

- The energy table had seven columns; on a phone the costs were cut off at the right edge.
- October 2026 was missing between September and November. The schedule `jeeves:energy` only
  builds the month that has just ended; the earlier months had been built by click, and October
  had simply never been built. Nothing ever looked back.
- Three Shelly firmware updates were listed. Christian asked whether they belong under
  "Braucht dich". Updates of plugs and meters rarely hurry; listed there they would always be
  lying around and blunt the list.

## Decision

- **Updates stay a board watch** (`house-updates`): house page and morning briefing ("3 Updates
  verfügbar" in the house section), never "Braucht dich", never a push.
- **Two exceptions, decided by code.** An update joins the house problems (watch `house`,
  "Braucht dich", push kind `house`) when it is a **security update** or has been offered for
  longer than `config.update_max_days` (default 14 days, counted from the board notice's
  `first_seen_at`). Home Assistant has no security flag: code looks for security words
  (`security`, `Sicherheit`, `vulnerab…`, `CVE-…`) in the update's `title` and
  `release_summary`, the vendor's own text, no model. The problem notice is built from the open
  board notices without a further call and resolves when the board notice does (installed or
  skipped). Its push is a fixed phrase ("Im Haus wartet ein Update auf dich."), never the device.
- **Missing months are filled in.** Each hourly run of `jeeves:energy` builds the due month and
  every month missing between it and the oldest stored report (at most 12 months back), newest
  first. A month without statistics is skipped for that run; a failed read stops the run until
  the next hour. Months before the oldest report are never chased, so a Home Assistant without
  old statistics costs no calls.
- **Wide tables on a phone are stacked.** Below 700 px the energy table (`stack-table`) shows
  each month as a block of label/value lines instead of scrolling sideways.

## Consequences

- "Braucht dich" stays for what needs action; routine firmware waits in the briefing.
- A security keyword in a harmless note can raise an update early; that errs on the safe side.
- A gap such as October is filled within an hour of the deploy, without a click.
- Not chosen: updates under "Braucht dich" in general, because they would always be there;
  a model judging how urgent an update is, because the rule must hold without one; filling
  every month back to the first statistics, because it would read Home Assistant each hour for
  months it can never have.
