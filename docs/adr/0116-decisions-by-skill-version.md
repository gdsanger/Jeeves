# ADR 0116: Decisions are measured per proposal and skill version

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0030, ADR 0045

## Context

The experience summary (ADR 0030) and the degree of autonomy (ADR 0045) count what happened to
Jeeves' work, but neither says how often a person took a proposal *as it was*, nor whether a
new version of a skill made that better or worse. Approvals after an edit, rule approvals,
expiries and failed executions were mixed into one count, and a proposal with three actions
could look like three decisions.

## Decision

- **One decision per proposal**, stored as a `Decision` row and rebuilt by code
  (`jeeves.orchestration.decisions`) from the proposal, its run and the audit log. No model.
  Rebuilding a period replaces its rows with the same values: the same data always gives the
  same totals. The hourly experience job rebuilds the last 120 days;
  `manage.py rebuild_decisions --days N` does it by hand.
- **Outcomes**, exactly one per proposal: approved unchanged, approved after an edit
  (`approvals.corrected`, `approvals.files_attached`, `approvals.file_detached`), rejected,
  approved by rule, expired, dismissed (an unclear proposal a person closed, "Erledigt" or
  "Verwerfen") and folded. Open proposals have no row.
- **Execution is its own field** (ok, failed, none). A failed action does not turn an approval
  into a rejection.
- **Skill version from the run** (`SkillRun.skill_version`, `AgentRun.agent_version`). A run
  that is gone, a version never recorded or a proposal without a run (reconcilers) leaves the
  version empty and `link_known` false: shown as unknown, never guessed.
- **Only missing metadata is stored**: the names of edited arguments (never their values),
  the run's version and task. Everything else stays where it is.
- **Human acceptance** = unchanged ÷ (unchanged + edited + rejected). Rule approvals,
  expiries, dismissals and folds are not in the denominator: nobody judged the content.
  Without a denominator the figure is "Keine Daten", never 0 % or 100 %.
- The experience summary skills see is unchanged and keeps its own count.

## Consequences

- Rows are selected by the proposal's creation time. A proposal decided after the rebuild
  window is not updated any more; 120 days covers the proposal lifetime many times over.
- Rejections code makes on the person's click (handed to another skill, taken over as a support
  case, reclassified) count as rejections: the person did not take the proposal as it was.
