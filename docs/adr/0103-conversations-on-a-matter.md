# ADR 0103: A conversation on a matter is analysed; its points are taken over by a click

- Status: Proposed
- Date: 2026-12-18
- Refines: ADR 0042, ADR 0065, ADR 0078, ADR 0084

## Context

On 18.12. Christian had a staff meeting in Teams with a transcript. He wanted to upload it on
the matter of that employee, have Jeeves summarise it at the matter, and turn what follows
from it into todos, or hand problems on. Checked against the code, this did not work: Jeeves
read no Word files (Teams exports `.docx` and `.vtt`); a matter skill got only 6,000 characters
per item, so an hour of talk was cut after a few minutes; open points of a summary stayed a
list, and "Aufgabe zum Vorgang anlegen" made one generic todo. Christian chose todos by click
over todos made automatically.

## Decision

- **Transcripts and Word files are read by code** (`jeeves.context.transcripts`), never by a
  model. WebVTT: timings, ids, notes and styling are dropped, consecutive cues of one speaker
  become one line `[mm:ss] Name: text`. Word: paragraphs, headings (`#`), list paragraphs (`-`)
  and table rows (` | `) in document order; headers, footers and comments are not read. A Word
  file's unpacked size is checked before it is parsed. Both are cut at 400,000 characters with
  a note. `reextract_uploads` reads such files stored without text before (deploy).
- **A skill on one file of a matter.** A matter skill may take `upload_urn`; code fills it with
  the file the person picks among the matter's files still in the context, or the newest one,
  never with a file outside the matter. The file reaches the skill in its own `<file>` section
  with the full context text limit (not the per-item limit of the `<matter>` section), and is
  not repeated there.
- **`matter-conversation` ("Gespräch auswerten")**, category C, no actions, writes nothing:
  summary, agreements, todos (title, detail, owner, due as said), problems (worth a support
  case) and open points. The result stays at the matter like every matter skill's result; its
  summary can become the matter's "Stand".
- **Points become something only by a click** (`jeeves.orchestration.matter_points`): a todo
  through `todos.capture` with a text built by code from the point (plus where it came from),
  attached to the matter; or a support case through `support.create` with the matter and the
  analysed file as references. "Alle übernehmen" takes every open todo point. Each point is
  taken at most once (`ResultTake`, unique per run, list and position). Only a successful run of
  a task the matter started counts. Nothing runs before the click; no model picks a point.

## Alternatives not chosen

- Todos made automatically after the analysis: a transcript yields too many or slightly wrong
  todos; Christian chose the click.
- Starting the case worker from the matter: it is built for unclear proposals about one mail or
  file (ADR 0101). A problem goes to a support case, which already ends in an issue or answer
  proposal; an unclear analysis gets the usual "Wie weiter?" including the case worker.
- Raising the per-item limit of the `<matter>` section: it would make every matter prompt
  larger; one file in its own section is the targeted way.
- A model reading Word files (vision): Word has a text structure that code reads exactly and
  for free.

## Consequences

- A transcript of one to one and a half hours fits the skill whole (`JEEVES_CONTEXT_TEXT_MAX_CHARS`,
  60,000 characters); longer ones are cut with the usual mark.
- Word attachments of mails are now readable too.
- Staff conversations are personal data. They belong to the instance of the organisation the
  conversation is about (an ISARtec talk into the ISARtec instance), not into another.
