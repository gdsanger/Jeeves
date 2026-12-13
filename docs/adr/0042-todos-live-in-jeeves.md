# ADR 0042: Todos live in Jeeves: capture, qualify, do or hand over

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0012, ADR 0015, ADR 0022, ADR 0027, ADR 0033, ADR 0040

## Context

Christian needs to write things down in seconds, on the phone or at the PC, e.g. at a
customer's: "bei Kalle: schau dir bei Gelegenheit TCC an, Problem beim Export". Later he wants
to work them up. Asked where tasks should live, he decided (2026-12-13): **centrally in
Jeeves**, replacing the tasks in KiGis. A task in Jeeves is qualified with the context Jeeves
has (Outline, Agira …) and then either done in Jeeves or handed to a business application for
further work (an Agira issue, a time entry in KiGis).

## Decision

- **Model `Todo`** ("Aufgabe", URN `jeeves:todo:<id>`) in `jeeves.orchestration`, distinct from
  `Task` ("Auftrag", work Jeeves itself does). `text` holds the person's raw words and never
  changes; `title`, `description`, `priority` (1 high … 4 "bei Gelegenheit"), `due_on`,
  `product` and the recommendation (`next_step`: self, agira, kigis_time) come from the
  qualification or the person's own edit. Status: open, handed over, done. One service:
  `jeeves.orchestration.todos`.
- **Capture** has one required field, the text. It is reachable as a card on the dashboard,
  as the page "Aufgaben" (field focused, Ctrl+Enter sends), as a PWA shortcut and share target
  (`/manifest.webmanifest`, GET `/aufgaben/?title&text&url` prefills, never saves by itself),
  and through the MCP tools `capture_todo` and `list_open_todos`, so Claude on the phone can
  take a dictated task. Capturing indexes the todo for keyword search (embeddings later via
  `jeeves:reindex`): it never waits for the embedding host.
- **Qualification** is a skill (`JEEVES_TODO_QUALIFY_SKILL`, default `qualify-todo`), queued on
  capture and on "Neu qualifizieren". It reads the todo in its own `<todo>` section and declares
  `context_sources: [search, agira_projects]` (hits from the context index without the todo
  itself; Agira's project list through the *read* tool `list_projects`). It declares no
  actions and writes nothing. Code (`todos.apply_qualification`, task followup
  `qualify_todo`) copies the result into the todo field by field, validated: an invalid
  priority, date or recommendation is ignored. A qualification that finishes after the person
  edited the todo is not applied; a failed or timed-out run marks the qualification failed.
- **Hand-over** uses the suggestion mechanism of ADR 0027 with `suggest_for: [todo]` (the
  skill must accept `todo_urn`): offers exist per todo, are shown with the todo and are not
  dismissed by an upload. A click starts the hand-over skill (first: `todo-to-agira-issue`,
  Agira `create_item`, project and type from rules on `result.product`, category C); the todo
  becomes "handed over" and the proposal waits in the inbox. If it is rejected, the todo can be
  reopened.
- **Done** closes a todo in Jeeves and dismisses its open offers.

## Alternatives

- Not a note that always goes to KiGis or Agira: Christian wants one task list, in Jeeves.
- Not qualification as a proposal with approval: it only changes Jeeves' own todo, the raw text
  stays, and the person edits or re-runs it with one click. Writes to business applications
  still need approval.
- Not the qualification choosing the Agira project: targets come from rules, as everywhere.
- Not a service worker or offline mode: ADR 0015 stays (PWA without offline); current Chrome
  installs a PWA from the manifest alone.

## Consequences

- Rules are needed per Agira project for `todo-to-agira-issue` (condition `result.product eq
  <Agira project name>`, targets `agira_project`, `agira_type`); without one the hand-over
  proposal is unclear.
- Next steps, not in this ADR: hand-over as a time entry in KiGis (needs duration and project
  from the person), migrating open KiGis tasks, due todos on the dashboard agenda, contexts as
  labels on todos.
- iOS has no share target and no manifest shortcuts; there the home-screen icon opens the app
  and the dashboard card captures.

## Amendment (2026-12-13)

- The first qualifications failed with HTTP 400: Anthropic's structured outputs reject numeric
  and length constraints (`minimum`, `maximum`, `minLength`, …) such as `priority: {minimum: 1,
  maximum: 4}`. The Anthropic provider now drops those keywords from the schema it sends; the
  runner still validates the answer against the full result schema, so the constraint holds.
  This also fixes `mail-to-kigis-task`, `draft-mail-reply` and `receipt-to-moneyplan-expense`.
- A failed qualification keeps its reason (`Todo.qualification_error`: the run's error type,
  `unclear` or `timeout`, never model text), shown on the todo in German.
