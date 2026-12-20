# ADR 0117: The control room shows what Jeeves contributes, per skill version

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0045, ADR 0114, ADR 0116

## Context

With decisions measured per proposal and skill version (ADR 0116), Christian wants to see per
skill whether a new version helps, what a run costs and, if he wants, how much time it saves.
Costs are easy to count twice: an agent run's `cost_eur` already contains its skill steps.

## Decision

- **Report under `/leitstand/beitrag/`** (`jeeves.orchestration.contribution`, read-only, no
  model) for 7, 30 and 90 days, by skill and version: decisions, the human sample size,
  unchanged acceptance, edit rate, rule approvals, failures (failed executions plus runs that
  ended in an error), completed runs and average booked cost per completed run.
- **Each charge once.** Costs come from `AiCall` rows of the window, each allocated to the run
  its `run_urn` names (a skill run, or an agent run's own calls; agent steps book under their
  own skill runs). What names no run is shown as "nicht zugeordnet". Allocated plus
  unallocated equals the total booked; `AgentRun.cost_eur` is never added.
- **Uncertainty is visible.** Decisions without a known version form their own row
  ("unbekannt"); fewer than 5 human decisions are marked "kleine Stichprobe"; no denominator
  shows "Keine Daten", never 0 %. A version comparison always shows both sample sizes.
- **Unusual changes:** when the newest version's acceptance differs from the one before by at
  least 20 points and both samples are large enough, the row links up to 10 of the newest
  version's edited and rejected proposals.
- **Time estimates only from the person's own baseline** (`ContributionBaseline`: minutes by
  hand and minutes to review, per skill): executed proposals × manual − human decisions ×
  review, never below 0. Labelled as an estimate, omitted without a baseline. Nothing else
  writes there.

## Consequences

- The report reads the stored decisions, so it is as fresh as the last hourly rebuild.
- Costs are counted by when the call was booked, decisions by when the proposal was created;
  a run at the edge of a window can land on one side for cost and the other for decisions.
