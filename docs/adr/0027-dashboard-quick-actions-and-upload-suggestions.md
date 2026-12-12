# ADR 0027: Dashboard, quick actions and upload suggestions

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0015, ADR 0024, ADR 0026

## Context

The approved dashboard draft has a butler core in the middle, "needs you", "right now", running
work, systems and costs, quick actions, an emergency stop and a dock where a file can be dropped
with or without an instruction. Without an instruction Jeeves offers three suggestions.

## Decision

- Skills declare offers in `jeeves.yaml`: `label` (German, max 80 characters), `suggest_for:
  [upload]` and `quick_action: true`. Agents may declare `label` and `quick_action`. A quick action
  runs without inputs, so its input schema must not require any. Same linter as before.
- Upload without instruction: every skill with `suggest_for: [upload]` becomes a `Suggestion` at
  once, in a fixed order. With two or more candidates a ranking skill (`JEEVES_SUGGESTION_SKILL`,
  default `upload-suggestions` on Claude Haiku 5.5) orders them in the background; the task
  carries `followup=rank_suggestions`. The model only ranks: names it invents are ignored, and the
  inputs are built by code from the upload (`upload_urn`, `filename`, `content_type`, the label as
  instruction). A failed ranking keeps the fixed order.
- A click on a suggestion turns it into a user task through the orchestrator; the other offers
  for the same file are dismissed. A new upload replaces older open offers. Nothing runs before
  the click.
- Dashboard figures come from `jeeves.orchestration.dashboard` (read-only): core state (paused,
  working, needs you, at your service), running tasks with agent steps, proposals that expire by
  tomorrow, connection health derived from the last tool invocations (no probing), AI health and
  costs today and this month. Core and running list refresh every 15 seconds with HTMX.
- The emergency stop sits in the header on every page.

## Alternatives

- Not a free choice of skill by the model: the model would pick from all skills, including
  writing ones, and the choice would depend on its daily form. Candidates come from declarations.
- Not health checks that call each service: they cost requests and can have side effects;
  the last real call is a good enough signal for now.

## Consequences

Calendar entries and due dates from business applications are not on the dashboard yet; they
follow with those connections. The file content does not reach the ranking skill yet (K4).
