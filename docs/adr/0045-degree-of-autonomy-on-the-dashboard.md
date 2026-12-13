# ADR 0045: Degree of autonomy on the dashboard

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0023, ADR 0026, ADR 0027, ADR 0036

## Context

Christian wants to see how much of Jeeves' work runs without him: the ratio of finished work
to the work that needed him (an approval, an unclear result, a correction). The figure also
tells which skills could move from category C/B to A by rule (step 4 of "Stand & nächste
Schritte"). Without a fixed definition the figure drifts with every change, so it is written
down here.

## Decision

- **Unit: a case.** Every finished task (done or failed) of the person, counted by
  `finished_at`, plus every proposal that belongs to no skill or agent run (reconcilers, ADR
  0038), counted by `created_at`. Proposals of a task's skill and agent runs belong to that task.
  Helper runs that only order suggestions (`Followup.RANK_SUGGESTIONS`) are not cases: they
  would inflate the figure with every upload.
- **A case needed the person** if a run ended unclear, the task or an executed action failed,
  or any of its proposals waited for a person or was decided by one: approved, corrected,
  rejected, discarded (unclear), left to expire, still pending. Otherwise it ran on its own: no
  proposal, or only category A proposals approved by rule and executed without error.
- **One reason per case**, most telling first: unclear, failed, rejected, corrected, expired,
  waiting, approved. The dashboard shows the reasons for 30 days.
- **Notices are not cases.** A notice (ADR 0036) reports the state of a business application
  (Sentry, Agira queue), not work Jeeves did, and would count against Jeeves for things it cannot
  change. A task a person starts from a notice (the Sentry analysis) is a case like any other.
- **Windows:** today (Europe/Berlin), 7 and 30 days rolling. The ring shows 7 days; the trend is
  the difference in percentage points to the 7 days before.
- **Per skill** (30 days, on the control room): cases, share without the person, reasons. A
  skill with at least 5 cases whose every case that needed the person was approved unchanged (an
  open proposal does not count against it) is marked "Kandidat für A". This is only a hint: a person writes the rule (ADR 0023); nothing
  changes a category by itself.
- **Computed by code, read-only** (`jeeves.orchestration.autonomy`), from tasks, runs, proposals
  and `approvals.corrected` audit entries. Nothing is stored, no model is called.

## Consequences

- The figure is honest about failures: a run that failed without needing a decision still
  counts as "needed you", because someone has to look at it.
- Cancelled tasks are not cases; a person stopped them before there was a result.
- If cases ever grow beyond what a page load can count, the figure moves into a daily snapshot;
  until then it is counted live.
