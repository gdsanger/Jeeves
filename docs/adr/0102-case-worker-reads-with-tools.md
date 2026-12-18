# ADR 0102: The case worker looks things up with reading tools and the code research

- Status: Proposed
- Date: 2026-12-18
- Refines: ADR 0101, ADR 0018, ADR 0037

## Context

The first real case (18.12., a customer reported that a change to the filters of a product
was not visible) showed two gaps. To answer "is there already an issue for this?" the case
worker could only search the context, which holds mail and uploads but not Agira; it found
nothing and called the step a dead end. And the issue skill ended with an error the case
worker could not read: the step carried the skill's reasoning, not its `error_type`, so
neither the model nor the case file said that no rule set the Agira project. Christian: the
connections have plenty of reading tools, the case worker should use them; and with the code
research a case could end in either a new issue or an answer to the user with what to do.
The concept had planned tools for stage S2 and allowed the code research without approval
(section 4.1: read only, only with a known product and a repository rule, one per case).

## Decision

- **A case worker may call reading tools itself** (`call_tool`, step kind `tool`). Which ones
  is decided by code: tools a person classified *read* (ADR 0037), not removed, of an enabled
  MCP connection, minus the connections in `JEEVES_CASE_TOOL_EXCLUDE`. Built-in Microsoft 365
  and web tools are not offered; their own rules stay (calendars only through the dashboard,
  ADR 0049; pages only from the ledger, ADR 0087). Write tools never: a write stays a skill
  proposal with approval.
- **Through the tool gate.** The call goes through `jeeves.connections.tools.call_tool` with
  the run's principal, so classification, invocation record and audit apply as for every
  other call. Arguments come from the model; for a read that is acceptable because nothing is
  changed and no target is set. They are checked against the tool's input schema before the
  call; a tool outside the list or invalid arguments make an error step without a call.
- **Results are data.** The text (or the structured content) is cut at
  `JEEVES_CASE_READ_MAX_CHARS` and kept on the step like a context read. A failed call is an
  error step and never counts as a finding. The same tool with the same arguments is not
  called twice. Each call is one attempt.
- **The model sees the available tools** as a compact list (connection/tool, description cut
  to 200 characters, argument names and types) in its system prompt.
- **One code research per case, without approval** (`research_code` with product and
  question, step kind `research`). The repository comes only from a support rule
  (`skill: support-case`, `result.product eq`, ADR 0086) evaluated by code for the product the
  model names; a product without such a rule is an error step, no research. It is the same
  read-only session as the support case's (ADR 0057, ADR 0083, ADR 0091), priced and booked on
  the agent run, so the case's cost limit counts it. It learns the task's fields, the mail or
  file text and the findings so far, each cut. At most `JEEVES_CASE_CODE_RESEARCH_MAX` per case
  (default 1, 0 switches it off); an interrupted research is never run again. Its result is
  data for the next decision; skills get what matters through their `hint`.
- **Errors are named.** A skill step keeps its `error_type`; the model sees it, and the case
  rules tell it that `missing_rule_target` means a rule is missing and retrying does not help:
  finish "partial" and name the skill and product. The case file shows the error in German.

## Consequences

- "Is there already an issue?" is answered in Agira itself, an invoice in KiGis; a customer
  report can end in a new issue or an answer with recommendations, both as proposals.
- The prompt grows with the number of reading tools; a connection with many irrelevant tools
  can be left out with `JEEVES_CASE_TOOL_EXCLUDE`.
- A missing rule is no longer a silent dead end; adding the rule stays Christian's step.
