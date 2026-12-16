# ADR 0085: The code research delivers its answer and explains a session without one

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0057 (read-only code research), ADR 0083 (code research digs deeper)

## Context

Every code research ended as "Ohne klares Ergebnis", whatever the case and repository, after
spending close to a euro. The page said nothing about why.

The cause was in the guard. With `output_format` (JSON schema), Claude Code returns the result by
calling its own tool `StructuredOutput` with the answer as input. The `PreToolUse` hook matches
every tool and allowed only `Read`, `Grep` and `Glob`, so it refused that call too. The model
researched, then could not hand over its answer; the session ended with
`error_max_structured_output_retries` or with plain text and no structured output, which the
validation turned into `unclear` / `unreadable_output`. The tests replaced the session by a stub
and never met the real tool. Reproduced with the bundled CLI against a local stand-in for the
Messages API: before the fix the hook denied `StructuredOutput` five times; after it, the
session ends `success` with the structured output.

Christian also asked for transparency: a developer must be able to see where an unclear result
comes from.

## Decision

- **The guard lets `StructuredOutput` through** (`code_research.OUTPUT_TOOL`). It carries the
  result back and reads or writes nothing; every other tool besides `Read`, `Grep` and `Glob`
  stays refused, and paths stay inside the checkout. The contract test names it as the one
  exception.
- **Every session leaves a diagnosis** (`Outcome.diagnostics`, stored on the case as
  `SupportCase.research_diagnostics`): how it ended (`subtype`), turns, whether a structured
  answer came, the schema errors of an answer that did not fit (path and message), the tool calls
  that were refused (tool and path or pattern, from the SDK's `permission_denials`), Claude
  Code's own error lines and the session's closing text. The case page shows the reason
  ("Warum: …") for unclear as well as failed research, and the diagnosis in a collapsible block,
  open unless the research is done. MCP `get_support_case` returns error and diagnosis too.
- A research the model itself calls unclear keeps its result and gets the reason
  `model_unclear`, so it is told apart from an answer that could not be read.
- **The audit log gets counts only** (subtype, number of refusals and schema errors), never the
  closing text: entries hold metadata only.

## Consequences

- The research delivers results; the cost of a session is unchanged.
- A future failure shows its cause on the page instead of a bare state.
- The diagnosis holds model text on the case, like the result itself; it is replaced by the next
  research and never written to the audit log or to logs.
