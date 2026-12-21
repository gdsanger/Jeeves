# Roadmap reconciliation (J28)

**Weiterentwicklung → Roadmap-Abgleich** proposes a Markdown patch for `docs/roadmap.md`. It is
read-only towards GitHub; you review the patch and open the normal pull request yourself.
Decision record: [ADR 0138](adr/0138-roadmap-reconciliation-from-development-evidence.md).

## Mapping

On the detail page of an **approved** improvement, enter a roadmap ID such as `J28` (`J` and two
digits) under **Roadmap-Zuordnung**, or leave it blank to clear it. The form is revision-checked
(a stale form is refused), an ID belongs to one improvement per owner, and reopening an
improvement clears its mapping. Changes are audited with IDs and revision only. Mapping works
while GitHub is unavailable: whether the ID exists in the roadmap is judged at reconciliation.

## Evidence rules

- Only your own explicit mappings count. A title match never creates a row.
- The ID must occur **exactly once** in the backlog table
  (`Done | ID | Deliverable | Priority | Effort | Requires`). Unknown and duplicate IDs are shown
  as findings and produce no row.
- The improvement needs a verified J24 issue in the configured improvement repository
  (`JEEVES_IMPROVEMENT_GITHUB_REPO`) and healthy J25 tracking for that issue and its
  explicitly associated pull requests. A failed, missing or in-flight tracking read is shown as
  unavailable and the already published row stays as it is.
- A merged pull request is shown as merged. If the live rollout marker (J27) or a cached
  comparison confirms the merge commit is running on this instance, a separate deployment
  observation is added. A published observation is kept until the instance reports that the
  merge is absent.
- The Done column, titles, scope, priorities and every other line stay untouched. A plan, an
  issue, a merge or a deployment never completes a package.

## What the patch contains

One table between `<!-- jeeves:roadmap-evidence:start -->` and
`<!-- jeeves:roadmap-evidence:end -->`, created once directly after the J28 brief. Rows are
sorted by ID; rows of IDs you do not map are preserved. Cells hold English static labels and
links to issues, pull requests and commits of the (public) improvement repository, nothing else.
Applying the patch and reconciling again yields an empty diff.

## Review and download

1. Open the page and choose **Roadmap jetzt abgleichen**. Jeeves reads `docs/roadmap.md` on
   `main` (at most 256 KiB, UTF-8, LF line endings, a final newline).
2. Review the findings, the rationale with source links and the diff.
3. **Geprüften Patch herunterladen** recomputes everything. If the roadmap, a mapping, a pull
   request state or the rollout evidence changed, you get a fresh preview instead. Otherwise
   you receive `roadmap.patch`; apply it with `git apply` and open a pull request. GitHub may have
   moved on since, so the normal review checks the patch against the current base.

Errors (file missing, GitHub unreachable, file too large, unexpected structure, private
repository, no read connection) leave everything unchanged and can be retried.

## Migration

`0050_improvement_roadmap_id` adds the blank-by-default `roadmap_id` and a partial unique
constraint. Existing rows stay unmapped. To roll back, reverse the migration; mappings are lost.
