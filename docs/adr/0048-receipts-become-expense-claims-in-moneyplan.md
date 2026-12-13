# ADR 0048: Receipts become expense claims in MoneyPlan

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0005, ADR 0027, ADR 0034, ADR 0047

## Context

ADR 0047 lets Jeeves read photos and scans. The trigger was a receipt (e.g. fuel) that Christian
paid himself and claims back from a client. MoneyPlan already has the whole expense workflow:
open claims with their receipt, a submission PDF, mailing it to the recipient who approves and
pays, and the status up to "reimbursed". Christian decided that this logic stays in MoneyPlan.
What was missing was a way to create a claim from outside, with the receipt.

## Decision

- **MoneyPlan offers the write, Jeeves proposes it.** MoneyPlan's MCP server gains
  `create_expense_claim` (open claim plus receipt in one transaction), `add_expense_claim_attachment`
  and the read tool `list_expense_claims` (MoneyPlan PR #134). Submitting and mailing the claim
  stay in MoneyPlan's UI; Jeeves has no tool for them and rebuilds none of it.
- **One skill, one action.** `receipt-to-moneyplan-expense` (category C, `suggest_for: [upload]`,
  label "Als Auslage nach MoneyPlan") reads the receipt from the upload's `<file>` section, i.e.
  the text the vision reading indexed (ADR 0047); while there is no text yet, the image is
  attached as for every skill. It returns date, gross amount, a short description and notes and
  writes nothing. Its one declared action calls `create_expense_claim` on the connection
  `moneyplan` after approval in the app.
- **What the model may set.** Only the receipt's values (date, amount, description, notes) come
  from the result; the result schema refuses a non-positive amount, a malformed date and any
  extra key. The receipt bytes are the upload the task names (`{from: file, path: upload_urn}`,
  resolved only at execution), the file name is the upload's own name. The target system is
  fixed by the connection slug; there is no recipient or object id to choose.
- **Approval.** The skill is category C and no rule is shipped: every claim is approved in the
  app, where Christian sees the values before anything reaches MoneyPlan. MoneyPlan refuses the
  same receipt (same date, amount and file) twice, so a second upload or a manual entry does not
  create a duplicate.

## Alternatives not chosen

- Building the claim, PDF and mail in Jeeves: duplicates working MoneyPlan logic and moves the
  decision to send money requests out of the application that owns it.
- A KiGis document or a plain PDF as the destination: the reimbursement workflow lives in
  MoneyPlan, not in KiGis.
- Two actions ("upload a file", then "create the claim" with `previous`): a claim without a
  receipt blocks MoneyPlan's submission, an uploaded file without a claim is an orphan.
- Letting MoneyPlan's own receipt recognition run again: Jeeves has already read the receipt,
  and a person checks the values before they are sent.

## Consequences

- Setup: in Jeeves, sign in to the `moneyplan` connection, "Werkzeuge abgleichen", classify
  `create_expense_claim` as write (and `list_expense_claims` as read). Without that, the
  proposal's action stops with `unknown_tool` or as blocked.
- A rule that makes the skill category A is possible later (e.g. for a known merchant), but
  is Christian's decision in the app, not part of this change.
