# ADR 0086: Support rules are maintained in the app

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0023, ADR 0057, ADR 0078

## Context

A support case gets its Agira project, issue type and GitHub repository only from rules
(`targets.agira_project`, `targets.agira_type`, `targets.github_repo` of the skill
`support-case`, matched on `result.product`). Christian maintained them in the Django admin as
JSON, looking up the project and type numbers by hand. He needs new products quickly and often,
and Agira already knows projects, issue types and each project's repository.

## Decision

- **A page "Support-Regeln"** (`/support/regeln/`, only `jeeves.orchestration.support_rules`)
  lists, creates, changes, pauses and deletes support rules.
- **It writes ordinary rules in one fixed shape:** skill `support-case`, one condition
  `result.product eq <product>`, an effect with targets only. The rules engine reads them like
  every other rule; nothing about how targets are decided changes. Rules of any other shape
  (more conditions, a category, `*`) are listed and left to the admin; the page never rewrites a
  rule it did not write.
- **Picked from Agira, checked against Agira:** the project comes from `list_projects`, the issue
  type from the new *read* tool `list_item_types` (Agira PR #816), both on the connection
  `agira`, loaded when the page opens. A pick that is not in the list is refused. Without the
  project list nothing is saved; without the type list a type number is accepted, so a missing
  tool does not block the page.
- **The repository** is typed as `owner/repo` or left empty; empty takes the repository Agira
  names on the chosen project (`github_owner`/`github_repo`). Code decides this when the rule is
  saved, so the stored rule always holds the value it acts on. No repository means no code
  research for that product.
- **One rule per product** (case-insensitive), so it is clear which rule a case follows.
- The card "Regel fehlt" on a case links to the product's rule or to the prefilled form instead
  of the admin.
- Every change is audited (metadata only). There is still no MCP tool that changes rules
  (ADR 0033): rules change only by a person in the app.

## Consequences

- Agira's MCP server has to be deployed with `list_item_types`, and the tool classified *read*
  in Jeeves, before types are offered as a list.
- Rejected: listing repositories through the GitHub token. Agira's projects already name their
  repository, and the read-only token is meant for cloning, not for a second API client.
- Rejected: a rules editor for all skills. The support rules have a fixed, small shape and a
  real need; a general editor would have to understand every condition and effect.
