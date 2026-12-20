# ADR 0127: Repeated, consistent decisions become reversible rule suggestions

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0023, ADR 0045, ADR 0116, ADR 0117, ADR 0118
- Issue: #133 (J18)

## Context

Jeeves records every human decision on a proposal (ADR 0116) and can simulate a rule change
against stored runs (ADR 0118). Christian still has to notice himself that he approved the same
kind of proposal unchanged twenty times and then write a rule in the admin. The decisions
already say it; Jeeves should propose the rule, show why, and make it easy to take back.

## Decision

- **Pilot: incoming invoices to KiGis**, keyed by the supplier the skill read
  (`incoming-invoice-to-kigis`, `result.supplier`). Other skills follow after the pilot.
- **Only in `jeeves.orchestration.learned_rules`, by code.** No model decides anything.
- **What counts:** approvals, edits and rejections by a person in the window, with a known
  run and version and an ok run that holds the key. Approvals by rule, expired, dismissed and
  folded proposals and incomplete records are left out. Decisions are grouped by key value and
  the run's contexts, so private and business cases never count together.
- **Threshold:** at least ten comparable decisions in 90 days and at least 90 % approved
  unchanged; nine are no pattern, nine of ten are. These are defaults
  (`JEEVES_LEARNING_WINDOW_DAYS`, `JEEVES_LEARNING_MIN_DECISIONS`,
  `JEEVES_LEARNING_MIN_AGREEMENT`). The person sets their own in the app, within bounds that
  keep a learned category-A rule a pattern rather than a coincidence: 14 to 365 days, 5 to 100
  decisions, 75 to 100 %. New thresholds apply from the next detection; an open suggestion
  that no longer meets them cannot be accepted.
- **The suggestion** shows its examples, its exceptions (edited or rejected cases), the
  contexts and the expected impact from a rule simulation of the active rules plus the
  candidate. The candidate is one rule of a fixed shape: key and contexts as conditions, a
  category as the only effect, never a target. The person may edit it; every edit drops the
  preview.
- **Accept, edit, decline, mute, revert.** Accept writes the rule only on the person's click
  and only after the constraints are checked again at that moment: pilot skill, fixed shape,
  a preview of exactly this candidate against the rules active now, the pattern still holding,
  and, if the preview would have run a case automatically that the person had edited or
  rejected, the person's explicit confirmation of those exceptions. The rules active before and
  the actor are kept. Decline and mute keep the pattern quiet for 30, 90 or 180 days. Revert
  disables the written rule (kept as history) and mutes the pattern; future runs follow the
  rules as they were.
- **Monitoring:** decisions on the pattern after activation are read (ADR 0116/0117); a failed
  execution or a case the person still edited or rejected is a regression, shown on the
  suggestion and in the control room.
- Detection runs hourly after the decisions are rebuilt (`jeeves:experience`) and on a click.
  Nothing is activated by the job.

## Consequences

- A third path writes rules besides the admin and the support rules: learned rules, in one
  fixed shape, only through the person's click.
- The emergency stop still holds category A back (ADR 0033); a learned rule changes the
  category, not the stop.
- Writing preferences (confirmed memory entries with sample drafts) are not part of the pilot;
  they follow once the rule pilot has been reviewed.

## Alternatives considered

- Not activating automatically after the threshold, because a rule is an approval decision and
  approvals stay in the person's hand.
- Not letting a learned rule set targets, because targets come from inputs and rules a person
  wrote, never from a pattern.
- Not deleting a reverted rule, because the history of what was active when must stay readable.
