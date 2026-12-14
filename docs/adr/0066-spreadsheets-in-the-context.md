# ADR 0066: Spreadsheets are read into the context by code

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0024, ADR 0028, ADR 0047

## Context

An uploaded `Crypto_Angermeier.XLSX` showed "Kein Text" on the sources page. Text extraction
(`jeeves.context.extraction`) knew the PDF text layer and plain text formats only; Excel files,
uploaded or arriving as mail attachments (both go through `index_upload`), were stored but not
searchable, and skills got no text for them. Vision (ADR 0047) is no answer: it reads images
and PDFs, a model reading a spreadsheet would be slow, costly and would guess at numbers that
the file states exactly.

## Decision

- **Code reads spreadsheets** in `jeeves.context.spreadsheets`, without a model: xlsx/xlsm
  (openpyxl), legacy xls (xlrd), ods (its `content.xml`) and csv/tsv (delimiter sniffed,
  UTF-8 or Windows-1252). The file name decides before the content type, case-insensitively
  (`.XLSX`), because mail clients often send `application/octet-stream`.
- **One table per sheet** under `## Blatt: <name>`: a line per row, cells separated by `|`,
  the first row as header, empty rows and trailing empty columns dropped. Dates in German form.
- **Formulas count with their saved value**, the one Excel or LibreOffice calculated last.
  Nothing evaluates a formula; a file never calculated (some generated exports) leaves such a
  cell empty.
- **Limits**, each stated in the text when it cuts: 30 sheets, 2000 rows and 40 columns per
  sheet, 300 characters per cell, 400,000 characters in all. A cut sheet still finds its first
  rows; a search hit never pretends to be the whole file.
- **Untrusted input:** XML is read with defusedxml present (no entity expansion), only cell
  values are read (no macros, links, embedded objects). A broken or password-protected file
  becomes `failed` with `spreadsheet_unreadable`, like a broken PDF.
- **Existing files are read again automatically:** `manage.py reextract_uploads` re-extracts
  uploads that are indexed as `empty`/`failed` but are spreadsheets now readable. It runs in
  the deploy's migrate step, stores keywords only and leaves the embeddings to the reindex job,
  so a deploy never waits for the embedding host. Removed sources (tombstones, ADR 0056) and
  vision readings stay untouched. A run with nothing to do reads nothing.

## Consequences

- Spreadsheets are found by keyword at once and by meaning after the next reindex run. Skills
  get the table text in their `<file>` section as data, like any other upload.
- Three small dependencies: openpyxl, xlrd, defusedxml.
- A broken spreadsheet is read again at every deploy (it stays `failed`). That costs one file
  read and is accepted.

## Alternatives not chosen

- Not vision for spreadsheets, because the numbers are in the file and a model would only add
  cost and errors.
- Not evaluating formulas (e.g. with a formula engine), because the saved value is what the
  person saw in Excel, and an engine is a large, risky dependency for a rare case.
- Not pandas, because it pulls in numpy for what is a row-by-row read.
- Not a "Neu analysieren" button for uploads, because the cause is a gap in Jeeves, not in the
  file; reading the affected files once after the deploy fixes all of them without a click.
