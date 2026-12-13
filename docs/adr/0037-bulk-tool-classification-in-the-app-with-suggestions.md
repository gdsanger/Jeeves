# ADR 0037: Bulk tool classification in the app, with suggestions

- Status: Accepted
- Date: 2026-12-13

## Context

Connecting KiGis brought 96 unclassified tools. Classifying them one by one in the Django admin is
not workable, and the admin was only meant as interim UI. MCP servers can describe their tools
with annotations (`readOnlyHint`, `destructiveHint`); KiGis derives them from its own L/S/K
classification.

## Decision

- Tools are classified on the connection page of the app (`/verbindungen/`), where logging in and
  syncing tools already happen: filter by connection, classification and name, tick several tools
  (or all), choose read, write or blocked.
- The catalogue stores each tool's MCP annotations. They are not part of the fingerprint: the
  model does not read them, and they never classify anything.
- `suggest_classification` derives a suggestion: `destructiveHint` → blocked (unlock when a skill
  needs it), `readOnlyHint` true → read, false → write; without annotations a reading name
  (`*_suchen`, `*_abrufen`, `list_*` …) without a writing word suggests read. No name ever
  suggests write.
- A suggestion only preselects. "Vorschlag übernehmen" classifies only the tools a person ticked.
- The form sends each tool with the fingerprint the person saw. `classify_tools` skips a tool
  whose fingerprint changed, that was removed or that has no suggestion. Each classified tool gets
  its own audit entry; target arguments stay unchanged (they are still set per tool in the admin).
- The admin keeps bulk actions through the same service as a fallback.

## Consequences

Classifying a new server takes a few clicks. Not chosen: classifying automatically from
annotations, because a server could then grant itself write access; suggesting write from names,
because a wrong guess there is the expensive direction.
