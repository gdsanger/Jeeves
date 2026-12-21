# Jeeves roadmap

**Status** · J01–J25 were implemented. J26 is in progress. J27–J28 remain open.
**Product goal** · Help Christian decide what needs attention today, keep promises and delegate recurring work with evidence that the automation behaves as intended.

Start with **J01–J03**. They correct misleading figures and missing search results without introducing new external actions. Start collecting decision data in **J07** while the budget work is under way. The first end-to-end assistant workflow is a confirmed promise that appears in the morning briefing, links to its source and disappears when fulfilled.

## Delivery plan

| Milestone | Outcome | Packages | Exit check |
| --- | --- | --- | --- |
| M1 · Reliable information | Trust the numbers, search results and spending controls | J01–J06 | Mixed currencies, stale sources, older matches and concurrent spending have regression tests. CI and production use a reproducible build. |
| M2 · Decisions and promises | Measure corrections, preview rules and track commitments | J07–J11 | A proposed rule can be compared with previous decisions. One promise can be tracked from an email to completion. |
| M3 · Daily work | Plan a realistic day and prepare meetings | J12–J15 | A person can review a day, prepare for a meeting and capture follow-up work on a phone. |
| M4 · Across projects | Link related work and suggest improvements | J16–J18 | A weekly review cites its sources. A suggested rule can be inspected, declined and reversed. |
| M5 · Development coordination | Trace an observed gap through issue, implementation and verification | J19–J28 | A confirmed gap can be reviewed, implemented and verified with links to its evidence. |

Milestones group outcomes. Only the dependencies in the backlog block a package. A lower-priority package can start when its dependencies are ready and higher-priority work is covered.

- **P0** protects the accuracy of everyday decisions or spending limits. Address first.
- **P1** delivers the main assistant workflows or makes delivery repeatable.
- **P2** extends convenience, reach or maintainability. Schedule around observed demand.
- **Effort** is an initial estimate in person-days for one developer, including implementation, tests and documentation. S = 1–2, M = 3–5, L = 6–10. Split L packages into the numbered steps below before scheduling. Estimates exclude waiting for real usage data, provider access and deployment windows.

| Done | ID | Deliverable | Priority | Effort | Requires |
| --- | --- | --- | --- | --- | --- |
| [x] | J01 | Correct invoice totals | P0 | S | — |
| [x] | J02 | Freshness per data source | P0 | M | — |
| [x] | J03 | Rank all matching records | P1 | M | — |
| [x] | J04 | Reserve AI costs across workers | P0 | L | — |
| [x] | J05 | Reproducible installation and updated setup guide | P1 | M | — |
| [x] | J06 | Split web views by workflow | P2 | M | — |
| [x] | J07 | Record decision outcomes by skill version | P1 | M | — |
| [x] | J08 | Quality, cost and time report | P1 | M | J07 |
| [x] | J09 | Simulate a rule before activation | P1 | L | J07 |
| [x] | J10 | Confirm and track promises | P1 | M | — |
| [x] | J11 | Detect promises in mail | P1 | L | J04, J10 |
| [x] | J12 | Suggest a realistic day plan | P1 | L | J02, J10 |
| [x] | J13 | Organize the home page around decisions | P1 | M | J12 |
| [x] | J14 | Prepare and follow up meetings | P2 | M | J02, J10 |
| [x] | J15 | Mobile capture and dictation | P2 | M | — |
| [x] | J16 | Link people, organizations and projects | P2 | L | — |
| [x] | J17 | Weekly business review | P2 | M | J02, J10, J16 |
| [x] | J18 | Learn from repeated decisions | P1 | L | J08, J09 |
| [x] | J19 | Catalogue existing capabilities | P1 | M | — |
| [x] | J20 | Detect a possible capability gap | P1 | L | J19 |
| [x] | J21 | Collect and merge confirmed observations | P1 | M | J20 |
| [x] | J22 | Assess frequency, impact and effort | P1 | M | J21 |
| [x] | J23 | Review improvement proposals | P1 | M | J21, J22 |
| [x] | J24 | Publish approved proposals as GitHub issues | P1 | M | J23 |
| [x] | J25 | Track issue assignment and implementation PRs | P2 | M | J24 |
| [ ] | J26 | Hand work to Claude and Codex | P2 | L | J24, J25 |
| [ ] | J27 | Verify improvements after deployment | P2 | L | J25, J26 |
| [ ] | J28 | Keep the roadmap current from verified evidence | P2 | M | J23, J25, J27 |

## M1 · Reliable information

### J01 · Correct invoice totals

**Start in** [KiGis parsing](../jeeves/orchestration/notices.py), [dashboard](../jeeves/orchestration/dashboard.py), [briefing](../jeeves/orchestration/briefing.py) and [board tests](../jeeves/orchestration/test_kigis_board.py).

1. Group outstanding and overdue amounts by normalized currency code using Decimal. Preserve invoice counts and partial payments. Keep missing currencies separate unless the source contract guarantees a default.
2. Use the same groups on the board, in the stored briefing, in HTML and in plain-text email. Keep historical briefings readable. Leave exchange-rate conversion out of this release.

**Accept when** a fixture with EUR 1,000 overdue and USD 500 due tomorrow shows two open totals and only EUR 1,000 overdue everywhere. A missing currency is flagged. An empty list and an old briefing both render correctly.

### J02 · Show when each source last succeeded

**Start in** [watches](../jeeves/orchestration/notices.py), [calendar sync](../jeeves/orchestration/calendar.py) and [health checks](../jeeves/orchestration/health.py).

1. Track last attempt, last complete success, result count, completeness and error code per connection and watch or calendar. Reuse an existing sync record where its scope matches. Record successful empty results.
2. Keep the last complete snapshot on failure. Mark partial results explicitly. Calculate freshness against each configured polling interval. Start with a warning after two missed intervals.
3. Display separate states for invoices, tasks, Agira and each calendar in the dashboard and briefing. Link persistent failures to the control room.

**Accept when** a fresh task sync cannot hide an invoice failure, a partial page cannot clear unseen items, and a successful empty calendar is distinguishable from a calendar that has never synced. Test with a fixed clock and a stopped worker.

### J03 · Rank before limiting search results

**Start in** [global search](../jeeves/orchestration/search.py) and [search tests](../jeeves/orchestration/test_search.py).

1. Reproduce the current cutoff with 30 recent body matches and one older exact title match at the default five results per area.
2. Compute the existing per-term score in PostgreSQL over all eligible rows. Preserve ownership filters, title weighting, recency and a stable final tie-breaker. Apply the result limit last.
3. Compare query plans and timings on representative data. Add indexes only where the measurements justify them. Keep the separate hybrid source search intact.

**Accept when** the older title leads for “Allianz Hausrat”, equally ranked rows have stable ordering, and another user's records stay excluded. Cover matters, tasks, support cases and research.

### J04 · Reserve costs before starting paid work

**Start in** [AI gateway](../jeeves/ai/gateway.py), [AI models](../jeeves/ai/models.py) and [code research](../jeeves/agents/code_research.py).

1. Document how to bound charges for each provider, including output limits, fallback models, long agent sessions and paid search. Distinguish enforceable ceilings from estimates. Refuse unbounded calls in strict mode.
2. Atomically check booked costs plus active reservations against the applicable monthly, daily and per-job limits. Reserve once per call before provider access. Release database locks before network I/O.
3. Settle actual usage once. Reconcile interrupted sessions and unknown charges conservatively. Show outstanding reservations in the control room. Define which period owns a call spanning midnight in Europe/Berlin.
4. Add optional background and interactive allocations and one alert per threshold at 75%, 90% and 100%. Compare estimates against actual usage in observation mode before enabling strict enforcement.

**Accept when** two workers requesting EUR 0.80 each against EUR 1 remaining cannot both start in strict mode. Test duplicate settlement, provider refusal, timeout, worker crash, month rollover and a fallback model. Unknown charges remain visible until reconciled.

### J05 · Make installations reproducible

**Start in** [project dependencies](../pyproject.toml), [CI](../.github/workflows/ci.yml), [Dockerfile](../Dockerfile) and [README](../README.md).

1. Select one locking workflow, for example uv with a committed lockfile. Resolve development and production groups together. Keep the currently supported Python versions explicit.
2. Install from the lock in CI and Docker, fail on drift and document how to update and roll back dependencies.
3. Replace the scaffolding status with the current capabilities, architecture overview, setup checks, a typical day and a link to this plan. Use sample data for screenshots.

**Accept when** a clean checkout can migrate a fresh PostgreSQL database with pgvector, run the CI checks and build the production image. Shared runtime packages resolve to the same versions. Changing a dependency without refreshing the lock fails CI.

### J06 · Split the web layer incrementally

**Start in** [views](../jeeves/web/views) and [forms](../jeeves/web/forms.py).

1. Inventory route names, decorators, HTMX fragments and test patch paths. Move one low-coupling area such as research into a views package while preserving imports.
2. Move mail, approvals, matters and support in separate changes. Extract forms alongside the relevant workflow where useful. Keep workflow logic in orchestration.

**Accept when** existing URLs, permission checks, redirects, template names and HTMX responses remain stable. Run import contracts and web tests after each move. Stop after the pilot if it increases coupling.

## M2 · Decisions and promises

### J07 · Measure decisions by skill version

**Start in** [experience aggregation](../jeeves/memory/service.py), [proposals](../jeeves/approvals/models.py) and [skill runs](../jeeves/skills/models.py).

1. Map existing audit events to human approval unchanged, human approval after editing, rejection, rule approval, expiry, dismissal and execution failure. Preserve the existing Experience summary used by skills.
2. Join decisions to skill version and run. Store only missing metadata such as edited field names. Keep execution success separate from approval. Mark incomplete historical links as unknown.
3. Define the human acceptance denominator as unchanged approvals + edited approvals + rejections. Count one decision per proposal, even when it contains multiple actions.

**Accept when** rebuilding the same period twice yields identical totals. A fixture with six unchanged, two edited and two rejected decisions yields 60% unchanged acceptance even with additional automatic approvals or expiries.

### J08 · Show what Jeeves contributes

1. Add a control-room report for 7, 30 and 90 days by skill and version. Show sample size, unchanged acceptance, edit rate, automatic approvals, failures and average booked cost per completed run.
2. Link unusual changes to relevant decisions. Make unknown data and small samples visible. Separate unallocated charges to avoid double counting agent and skill costs.
3. Offer optional time estimates based on a user-entered manual baseline and review time. Clearly label estimates and omit them when no baseline exists.

**Accept when** the J07 fixture reconciles with the report, zero denominators show “Keine Daten”, and the same charge appears once. A version comparison shows both sample sizes.

### J09 · Simulate rule changes

**Start in** [rule engine](../jeeves/rules/engine.py) and [skill runs](../jeeves/skills/models.py).

1. Separate evaluation of an explicit ordered rule set from loading active rules. Run the existing contract tests against both entry points.
2. Reconstruct available facts from stored runs for one selected skill and period. Compare the current rule set with a candidate using identical inputs. Report missing facts, changed targets, category changes and conflicts with recorded human decisions.
3. Show a reviewable diff with sample cases and coverage. Bind it to the candidate and active rule versions. Require a fresh preview after either changes. Keep activation separate.

**Accept when** a fixture of ten cases with two missing inputs reports eight comparable and two skipped. A newly automatic action is highlighted. Simulation calls no provider or business tool, creates no live proposal and changes no active rule.

### J10 · Track promises manually first

**Start in** [todos](../jeeves/orchestration/todos.py), [follow-ups](../jeeves/orchestration/follow_ups.py) and [matters](../jeeves/orchestration/matters.py).

1. Model who owes what to whom, direction, optional due date, original source, linked matter and status. Reuse Todo for the person's next action. Link existing sent-mail follow-ups to avoid duplicate reminders.
2. Provide “Von mir zugesagt” and “Warte auf andere” lists. Support confirming, rescheduling, completing, cancelling and reopening with history.
3. Include confirmed due and overdue commitments in the briefing. Show undated commitments in a review list.

**Accept when** a Friday promise can be entered from a matter, moved to Monday and completed. It appears once on the correct day and drops out after completion. A reply alone cannot mark a promise fulfilled.

### J11 · Extract candidate promises from mail

1. Create a structured skill for incoming and outgoing messages with direction, responsible party, quoted evidence, source reference, date expression and uncertainty. Check which sent-message content is available before expanding intake.
2. Resolve relative dates against the original message date and local timezone. Route ambiguous dates and parties to review. Deduplicate quoted replies and repeated processing by source and commitment.
3. Start with suggestions only. Offer confirm, edit, link to existing commitment and dismiss. Record outcomes through J07 where available. Pilot with a manually labelled set of German messages.

**Accept when** the set includes “bis Freitag”, an ambiguous “demnächst”, a negation, a forwarded promise and a repeated quote. Every suggestion opens the source. No reminder, outgoing mail or confirmed commitment arises from an unreviewed suggestion. Report missed and incorrect suggestions before expanding the pilot.

## M3 · Daily work

### J12 · Build a day plan from real availability

**Start in** [calendar](../jeeves/orchestration/calendar.py), [dashboard](../jeeves/orchestration/dashboard.py) and [briefing](../jeeves/orchestration/briefing.py).

1. Add optional duration, earliest start, blockers and priority to tasks. Let the person configure working hours, buffers and focus periods. Make missing estimates explicit.
2. Merge overlapping busy intervals across calendars. Fit unblocked work into free time in order of commitments, deadlines and priority. Explain why each item was chosen and list work that did not fit.
3. Suggest up to three priorities with editable time blocks. Preserve pinned choices on recalculation. Use local snapshots and keep calendars read-only. When availability is stale, show priorities with a warning and omit precise slots.

**Accept when** a 90-minute task cannot fit into two disconnected 45-minute gaps unless splitting is explicitly allowed. Test overlapping meetings, all-day events, daylight saving changes, a blocked task, stale data and an overloaded day.

### J13 · Make the home page a daily workspace

**Start in** [home](../jeeves/web/templates/web/home.html) and [control room](../jeeves/web/templates/web/control_room.html).

1. Reuse existing HTMX cards for decisions, today's plan, open promises and completed work. Put expiring approvals and urgent failures first. Retain quick capture and direct access to the emergency stop.
2. Move detailed diagnostics to the control room. Keep a compact warning and source freshness on the home page. Let the person collapse less useful sections.
3. Test mobile and desktop with an empty day, many pending decisions and a paused system. Compare the number of steps to reach the next decision before and after the change.

**Accept when** the user can open the highest-priority decision in one action, return without losing position and see that a completed item disappears on refresh. HTMX refreshes preserve active form input and keyboard focus.

### J14 · Prepare meetings and turn notes into follow-ups

1. Let the person link a calendar event to a matter or selected contacts. Respect [ADR 0049](adr/0049-calendar-appointments-today-and-tomorrow.md) by using existing event metadata and explicit links. Participant lists and meeting bodies remain outside calendar intake.
2. Assemble recent communication, promises, open issues and decisions with links and freshness indicators. Skip unlinked private meetings. Add optional contact suggestions after J16.
3. Accept notes or a supplied transcript. Draft decisions, tasks, promises and a follow-up email for review. Route approved actions through existing services. If AI generation is enabled, use J04 before enabling background processing.

**Accept when** a linked meeting has a source-backed preparation page. A private event shows no inferred contacts. Reprocessing notes cannot create duplicate tasks. Sending a draft still requires the normal approval path.

### J15 · Capture work on a phone

1. Give text, photos, shared files and links one quick entry point using existing upload and task flows. Add a desktop keyboard shortcut and a manual fallback where sharing is unavailable.
2. Start dictation with the device keyboard. For optional in-app recording, document transcription provider, cost and retention before enabling it. Show recording state and an editable transcript.
3. Let the person choose task, note or matter and review inferred dates and people. Handle interrupted uploads and retries with a stable capture identifier.

**Accept when** a phone can capture a task with one hand, denied microphone access leaves text entry usable, and retrying an interrupted submission creates one item. Test on the actual target devices before enabling a share target by default.

## M4 · Across projects

### J16 · Connect people, organizations and projects

**Start in** [context models](../jeeves/context/models.py), [matters](../jeeves/context/matters.py) and [global search](../jeeves/orchestration/search.py).

1. Model entities and typed relationships in PostgreSQL. Record context, source URN, external identifier, confirmation state and validity. Keep personal and business contexts separate by default.
2. Import candidate links from one customer and one project first. Match stable external IDs before suggesting name-based matches. Provide review, merge, undo and split controls.
3. Build a customer view with contacts, open issues, invoices, promises and recent communication. Link each fact to its origin. Add commitment links once J10 is available.

**Accept when** two people with the same name remain distinct, repeated imports create no duplicate links and undoing a merge restores both histories. Search and customer views respect context boundaries.

### J17 · Produce a weekly business review

1. Calculate waiting time, overdue invoices per currency, aging support cases, recurring errors and outstanding commitments from stored snapshots. Define a configurable reporting week and compare with the previous complete week.
2. Group findings by confirmed customer or project. Include the supporting records, data age and a suggested next action. Mark unavailable sources and avoid conclusions from partial data.
3. Start with a manually generated report. After two reviewed cycles, offer a scheduled in-app report using the existing worker. Use deterministic figures and make any AI commentary optional and subject to J04.

**Accept when** replaying a fixed week produces the same totals. A missing KiGis sync appears as unavailable. One issue linked to several messages counts once. No external report is sent automatically.

### J18 · Turn repeated choices into reversible suggestions

**Issue brief** · Suggest a reversible rule after repeated human decisions show a stable pattern. [Issue #133](https://github.com/gdsanger/Jeeves/issues/133) · [PR #145](https://github.com/gdsanger/Jeeves/pull/145)

**Start in** [learned rules](../jeeves/orchestration/learned_rules.py) and [ADR 0127](adr/0127-repeated-choices-become-reversible-rule-suggestions.md).

1. Pilot incoming KiGis invoices grouped by supplier and context. Default to ten comparable human decisions in 90 days with at least 90% approved unchanged. Exclude automatic approvals and incomplete records.
2. Show supporting examples, exceptions, affected contexts and expected impact using the J09 simulation. The suggested rule may change the approval category.
3. Allow accept, edit, decline, mute and revert. Record the previous rules and the actor. Recheck the pattern and simulation before activation. Monitor changed decisions and failures using J08 and surface regressions.

**Accept when** nine examples yield no suggestion under the pilot threshold. Nine consistent decisions out of ten produce a reviewable candidate. A rejected suggestion stays muted for the selected period, a changed candidate requires a new preview and rollback restores prior behavior for future runs.

**Open follow-up · Writing preferences (P2, after pilot review).** Prepare a reviewable memory entry from repeated human edits in the same context. Show sample drafts with and without the candidate, then allow confirmation, editing, dismissal and removal. Accept when another context cannot trigger it, the entry influences future drafts after confirmation and removal restores the prior behavior.

## M5 · Coordinate Jeeves development

### J19 · Catalogue existing capabilities

**Issue brief** · Give Jeeves a machine-readable list of user outcomes and their prerequisites.

1. Give each capability a stable ID, an explanation and references to its implementation, skills, agents and tools.
2. Export the catalogue and resolve missing prerequisites against the local installation.
3. Validate references and tool classifications without making provider calls.

**Accept when** a disabled skill or an unclassified tool leaves the capability visible with a structured explanation. An absent catalogue entry does not establish a product gap on its own. [#147](https://github.com/gdsanger/Jeeves/pull/147)

### J20 · Detect a possible capability gap in a case

**Issue brief** · Let the person ask what was missing when Jeeves could not finish a concrete case.

1. Accept a case, support case or matter with a bounded excerpt and an optional hint.
2. Compare its need against J19. Distinguish an existing capability, missing prerequisites, a possible gap and an inconclusive assessment.
3. Require a verbatim excerpt for a usable result and keep it linked to the source.

**Accept when** invalid evidence and invented catalogue IDs produce an inconclusive result, and a user can review the findings from their own case. [#149](https://github.com/gdsanger/Jeeves/pull/149)

### J21 · Collect confirmed observations

**Issue brief** · Collect repeated instances of an unmet need without losing the source evidence.

1. Confirm a J20 finding and either create a named group or add it to an existing one.
2. Match normalized titles within the same owner's collection and allow deliberate merging of differently named groups.
3. Keep the references and old links and count each source record once.

**Accept when** three checks from two matters show two sources, repeated confirmation creates no duplicate, and merging preserves the underlying checks. [#151](https://github.com/gdsanger/Jeeves/pull/151)

### J22 · Assess frequency, impact and effort

**Issue brief** · Show how often a gap occurs and whether it is worth investigating.

1. Report distinct sources in total and first confirmed within 90 days.
2. Estimate impact per affected case and qualitative implementation effort using observations and the capability catalogue.
3. Verify cited IDs, show unknown where support is missing and flag estimates when evidence changes.

**Accept when** repeated checks of one source count once, invalid references cannot support a rating and adding evidence marks the assessment stale. [#153](https://github.com/gdsanger/Jeeves/pull/153)

### J23 · Review an improvement proposal

**Issue brief** · Turn a confirmed gap into a proposal for a clearly stated outcome.

1. Prepare a proposal from a confirmed gap and link its evidence and available assessment.
2. Let the person edit the desired outcome, mark it for discussion, defer it, decline it or approve it for planning.
3. Preserve revision and decision history.

**Accept when** an old browser tab cannot overwrite an approval, the proposal remains reachable after merging source groups, and approving records the agreed outcome in Jeeves. [#154](https://github.com/gdsanger/Jeeves/pull/154)

### J24 · Create a GitHub issue after publication approval

**Issue brief** · Publish an agreed desired outcome to the configured project repository.

1. Prepare a category C approval with repository, exact title and brief.
2. Reuse the GitHub issue tool and link the returned issue to the original proposal.
3. Reuse a pending publication and stop after an ambiguous response until it is inspected.

**Accept when** the result is one verifiable issue link, private evidence stays in Jeeves and duplicate submission cannot send the write twice. [#155](https://github.com/gdsanger/Jeeves/pull/155)

### J25 · Follow implementation in GitHub

**Issue brief** · Show who owns an approved issue and where its implementation stands.

1. Read issue state and assignees through the GitHub read connection.
2. Let the person associate same-repository PRs by number or URL. Show draft, open, merged or closed without merge for each one.
3. Keep the last known state and timestamp after failed refreshes.

**Accept when** an existing published issue begins tracking, updates to an associated PR appear in Jeeves and a failed poll preserves the last observed state. [#156](https://github.com/gdsanger/Jeeves/pull/156) · [#157](https://github.com/gdsanger/Jeeves/pull/157)

### J26 · Hand approved development work to Claude and Codex

**Issue brief** · Let the person start an explicit planning, implementation or review run from an improvement.

1. Prepare an approval for one GitHub Actions run against the published issue. For review, use an open PR targeting `main` and deliberately associated in J25.
2. Use GPT-6.2 Sol with High reasoning for planning and review and Claude Sonnet 5.5 for implementation. Pass the approved issue through GitHub. Give review the PR diff and record its head revision.
3. Return a verifiable Actions run link and publish the plan, implementation patch or review as a run artifact. Keep publication of code and merging under human control.
4. Distinguish a definite local refusal from an ambiguous dispatch. Avoid resubmission when a run may already exist.

**Accept when** each stage exposes its exact target before approval, duplicate clicks do not start a second run, approved runs are linked in Jeeves and the workflow outputs the expected artifact. [#160](https://github.com/gdsanger/Jeeves/pull/160)

### J27 · Verify improvements after deployment

**Issue brief** · Check whether the agreed improvement works for the cases that led to it.

1. Record the expected outcome and how to verify it. Choose a baseline and observation window for each improvement.
2. Resolve a deployed revision through existing deployment records and the associated PR. Keep deployment and verification as separate states.
3. Compare follow-up observations against the agreed check. Show supporting cases and allow the person to record incomplete evidence or a regression.

**Accept when** a merged PR alone cannot mark verification complete, an unsuccessful rollout leaves tracking open, and a deployed improvement can be evaluated against a source-linked check with a reproducible result.

### J28 · Keep the roadmap current from development evidence

**Issue brief** · Reduce manual status upkeep while keeping priorities and scope under human control.

1. Map roadmap IDs to approved proposals, GitHub issues, PRs and deployment or verification records.
2. Compare verified states with the documented roadmap. Surface stale entries and prepare a reviewable Markdown diff with supporting links.
3. Route changes through the normal approval and PR process. Keep priority changes, new work and closures explicit.

**Accept when** running reconciliation twice produces no duplicate entries, an ambiguous link remains a suggestion and no roadmap item becomes complete without the defined evidence.

## Original delivery sequence

| Order | Change to ship | Evidence to attach |
| --- | --- | --- |
| 1 | J01, one change covering board and briefing | Mixed-currency fixture, rendered totals and historical briefing test |
| 2 | J02, first KiGis, then Agira and calendar | Screens for successful empty, stale and partial results |
| 3 | J03, regression test followed by ranking change | Before/after ordering and query timings |
| 4 | J04, design decision and concurrent reservation test, then provider rollout | Charge bounds by provider, recovery test and observation report |
| 5 | J07 and J10 as independent pilots | Reconciled decisions and a promise visible in the briefing |

This sequence records the original rollout plan.

## Completion checklist for each package

- [ ] The work item records its ID, owner, scope, dependencies and acceptance examples. Mark it done in the backlog only after verification.
- [ ] Add regression tests for the acceptance cases. Run the relevant checks from [CI](../.github/workflows/ci.yml), including formatting, lint, import boundaries, migration checks, skill and agent validation and Django tests against PostgreSQL with pgvector.
- [ ] Keep user-facing text in German with gettext. Verify changed screens on mobile and desktop, including empty, stale and failure states where applicable.
- [ ] Preserve the [project invariants](../CLAUDE.md). Use the existing gateway, tool classifications, approval flow, audit log and emergency stop. Keep live external writes out of simulations and tests.
- [ ] For schema changes, document migration, handling of existing data and recovery. For new background behavior, document how to disable it and what happens to queued work.
- [ ] Record new architectural decisions in the [ADR index](adr/README.md). Attach test results and update operational documentation before rollout.
