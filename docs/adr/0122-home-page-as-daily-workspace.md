# ADR 0122: The home page is a daily workspace

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0041, ADR 0081, ADR 0113, ADR 0119, ADR 0121
- Issue: #128 (J13)

## Context

The home page grew tile by tile. The most urgent decision (an approval that expires today, a
failure of Jeeves itself) sat somewhere in "Braucht dich" in creation order, "Jetzt gerade"
repeated the oldest proposal, and diagnostics (every connection, costs, backup, health list)
took a whole column. Polled cards replaced themselves every 15 to 120 seconds, also while
the person was typing or had a button focused in them.

## Decision

- **Order of decisions is code:** `jeeves.orchestration.workspace.decisions` ranks open
  proposals and notices: approvals ending today first, then urgent failures (notices about
  Jeeves itself and Sentry errors), then other proposals and other notices, oldest first. The
  card and its HTMX refresh read the same order; the first item is one button ("Als
  Nächstes"). Opened from there, a proposal shows "Zurück zur Übersicht" (kept in the session
  across the decision's redirect) back to the card.
- **Layout:** left: decide and today (Braucht dich, briefing, day plan, quick capture,
  appointments, open promises); middle: Jeeves himself on top, one below the other (core
  "Zu Diensten", autonomy, suggestion, quick actions), then done today, info, matters; right:
  system (compact status, running, boards). On a phone the columns stack in this order. The
  emergency stop stays in the header on every page. (Amended 2026-12-21: Christian wants core,
  autonomy and quick actions back in the middle column, as in the original dashboard.)
- **Diagnostics live in the control room** (new section "Systeme": AI, connections, backup,
  costs). The home page keeps one compact line with the worst state, at most three problems and
  only the sources that are not fresh (ADR 0113). (Amended 2026-12-24: Christian wants
  this month's AI costs against the budget back at a glance, so the right column has its own
  card "KI-Kosten"; the breakdown stays in the control room.)
- **Done today:** closed todos and decided proposals of today, plus the count of tasks Jeeves
  finished. A decided proposal leaves "Braucht dich" on the next refresh and shows up here.
- **Foldable cards:** every card with `data-fold` can be collapsed; the choice is the person's,
  kept per browser in `localStorage`, re-applied after each refresh. Nothing is stored on the
  server.
- **Refresh guard:** a polled refresh is skipped while the card holds the keyboard focus or a
  form field that differs from its loaded value (`workspace.js`); the next poll tries again.
  Only the card's own poll is held back: an answer to a click inside the card (e.g. "Zur
  Kenntnis genommen" on the Info card) is always swapped in, although the clicked button still
  holds the focus.

## Consequences

- Steps to the next decision: before, scroll to "Braucht dich" (second card on the phone, after
  an unread briefing), find the expiring item by hand among items in creation order, open it;
  now one tap on the first button, which is the first thing on the page on a phone.
- A card being edited may show data up to one interval later than others; that is the price of
  never losing typed input.
- Rejected: a server-side layout preference (the fold state is a per-device habit), and a
  separate "next decision" card besides "Braucht dich" (two places for one list drift apart).
