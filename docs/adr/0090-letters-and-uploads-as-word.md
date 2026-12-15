# ADR 0090: Letters and uploads as Word

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0056, ADR 0089

## Context

Stage D2 of the concept "Office-Dokumente im eigenen Erscheinungsbild": the letter drafts of
`source-letter` (privately, for Perculasoft and now for GDS) should become real letters in the
sender's look, and an uploaded TXT, Markdown or HTML file, or a mail, should become a Word file.
Christian decided that Perculasoft business letters are written in Jeeves, not in KiGis.

## Decision

- **Letters are a document kind** (`kind: brief` in the document model): optional `recipient`
  (at most 10 lines) and `signature`. The renderer lays it out after DIN 5008 form B: the
  letterhead (logo, name, sender block) only on the first page, the return-address line from the
  first three sender lines, the address field, date on the right, the subject in bold, the text,
  and the typed name. The name is `Brand.signature`, else the first sender line.
- **The letter's sender is its context label** (`privat`, `perculasoft`, `gds`), chosen by the
  person when the letter is drafted. Its brand is that label's brand; without one the neutral
  look under the sender's name. The model only wrote recipient, subject and text; code adds
  letterhead, date (the draft's day, written out in German) and the typed name.
- **Uploads without a model:** `.txt` keeps its lines and paragraphs as written (no markup is
  read), `.md` goes through the Markdown converter, `.html` through `jeeves.documents.html`, a
  parser that reads structure only (headings, paragraphs, lists, tables, quotes, pre, bold,
  italic, code, `https://` links); scripts, styles and every other attribute are dropped. At most
  2 MB.
- **Structure with a model, on a click:** the skill `structure-document` (category A, no
  actions, text in its `<file>` or `<mail>` section as data) returns the document's structure
  with inline Markdown; it is told not to rewrite, shorten or add. Code reads its result
  tolerantly (unknown blocks skipped, tables padded, levels clamped). The result is stored as the
  skill run's result, with its origin; the file is rendered from it on every click, so a new
  brand or renderer fix applies without another model call. Texts over 40,000 characters are not
  offered (one answer could not hold them).
- All of it lives on the source page (`jeeves.orchestration.sources` offers and runs,
  `jeeves.orchestration.office` builds files); downloads check that the run belongs to that
  source and skill.

Rejected: `.dotx` templates per brand (every brand is fully described by its fields; a template
would be a second place for the same look); storing the rendered `.docx` (deterministic, so a
stored copy would only be a second truth); letting the model write letterhead, date or closing
name (they are known facts); structuring every upload on ingest (costs for files nobody exports).

## Consequences

- New migration `jeeves_documents 0002` (`Brand.signature`).
- Contract tests: `jeeves.documents.tests` (HTML never reaches the file as HTML, plain text
  keeps its markup characters, letter layout) and `jeeves.orchestration.test_source_word` (a run
  of another source or skill is refused, the structuring skill writes nothing).
- Next stages, each on Christian's go: D3 PowerPoint, D4 Excel.
