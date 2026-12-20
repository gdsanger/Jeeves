# ADR 0133 · Publish approved improvements as GitHub issues

- Status: Proposed
- Refines: ADR 0106, ADR 0132

A planning approval captures the desired outcome of an improvement. From that record the
person can prepare a category C approval with one GitHub `create_issue` action. The destination
is the installation's `JEEVES_IMPROVEMENT_GITHUB_REPO` setting. An empty setting disables the
handoff. Configure a `gh_issues` connection that serves the repository and classify
`create_issue` as write, using the existing GitHub tools setup from ADR 0106.

The approval previews the repository, title and exact body. GitHub receives the title and
approved brief. Quotes, case links, assessment notes and other internal material stay in Jeeves.
The repository is a protected target and the preview text is changed at the improvement before
a new approval is prepared. Approval uses the existing fingerprint and tool gate.

Preparing a handoff again reuses a pending approval. Changes to the improvement cannot proceed
while the handoff is pending, executing or may already have written. A rejection, expiry or a
definite tool-gate refusal can be followed by a fresh preview. An ambiguous result is surfaced
for inspection so an automatic retry cannot create a duplicate.

Jeeves reads the result from the action execution ledger. It constructs the issue link from
the approved repository and verified positive issue number. The approval's run URN points back
to the improvement. No second Issue record or separate GitHub credential is introduced.
