# ADR 0075: Ways forward from an unclear proposal

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0051

## Context

ADR 0051 gave an unclear proposal two closings, "Erledigt" and "Verwerfen". Christian: "wenn
etwas als unklar eingestuft wird, kann es nur verwerfen oder erledigen. Da brauchen wir mehr."
The case at hand: the mail butler saw a bug report about the Fura software (Optana) and ended
unclear. "Falsch eingeordnet?" (ADR 0060) was already on the page, but folded away and phrased
as a correction, and nothing let Christian say what Jeeves had missed, or keep the case as a
task. Info mails (ADR 0062) and sources (ADR 0056) already had these follow-ups.

## Decision

An unclear proposal shows a card "Wie weiter?" (`jeeves.orchestration.unclear`), built by code
from the proposal's *subject*: the mail of a skill run or of the butler's event, else the first
of `upload_urn`/`attachment_urn`/`todo_urn`/`source_urn` in the run's inputs. Nothing runs
before a click; no model picks an option.

- **Mit Hinweis erneut versuchen**: the same skill or agent runs again with the inputs it had,
  as a task of origin `user` with the original trigger. The person's hint is added only if
  the skill or agent declares `hint` (or `instruction`) in its input schema; an old hint is
  replaced. One open run per skill or agent and trigger. The new proposal is approved as usual;
  the unclear one closes as "Erledigt" with a note naming the new task. A Sentry analysis
  keeps its own "Neu analysieren" (ADR 0040).
- **Als Aufgabe übernehmen**: the person's text, prefilled by code from title, summary, the
  run's reasoning and the source, becomes a todo through `todos.capture`; the proposal closes
  as "Erledigt" with the todo in the note.
- Shown, not rebuilt: "Stattdessen" (the reclassify options of ADR 0060, open on an unclear
  proposal), "Stattdessen" for uploads (ADR 0052), the matter panel (ADR 0065), "Support
  ausarbeiten" (ADR 0057), the source page with all its actions, and "Passende Skills
  vorschlagen" (ADR 0067). Those that only add or look leave the proposal open; the person
  closes it when the case is handled.
- The mail butler and the skills it most often ends unclear on (`triage-mail`,
  `mail-to-agira-issue`, `mail-to-kigis-invoice`, `mail-to-kigis-task`) declare `hint`. The
  butler passes it on to its steps. A hint is the person's note about the case; it never sets
  a recipient or target, those still come from inputs and rules.

## Consequences

- An unclear case can be pushed forward in one click instead of being closed and redone by
  hand.
- A retry is a person's click, not an automatic restart, so the rule "an agent that has
  written is never restarted automatically" (ADR 0025) still holds.
- Skills without a declared `hint` run again unchanged; adding the input is a skill change
  through git, as usual.
