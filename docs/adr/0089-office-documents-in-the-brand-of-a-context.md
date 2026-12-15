# ADR 0089: Office documents in the brand of a context

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0024, ADR 0087

## Context

Christian wants Jeeves to turn text it already has (research reports, a matter's summary,
letters) or text he uploads (TXT, MD, HTML) into good-looking Word, PowerPoint and Excel files,
in the look of the context they belong to: private, Perculasoft, GDS. The concept was agreed on
15.12.2026 (Outline: "Konzept: Office-Dokumente im eigenen Erscheinungsbild"). Decided there:
the brand hangs on the context label; GDS is the context `gds`; Perculasoft letters are written
in Jeeves too (not only in KiGis); start with stage D1.

A model that writes `.docx` itself, or code that writes it, gives a slightly different document
every time and cannot be checked. KiGis solved the same problem for invoices (its ADR-011:
"Claude delivers content, the template delivers the layout").

## Decision

- **Brand per context label** (`jeeves.documents.models.Brand`): label, name, five colours,
  heading and body font, logo (PNG/JPEG through `jeeves.storage.service.store`, delivered only
  through an authenticated view with `nosniff`), sender block and footer. Brands are instance
  data, kept in the database and maintained under *Einstellungen → Erscheinungsbild*; nothing of
  them is in the repository, so the ISARtec brand exists only on the ISARtec instance.
  `manage.py import_brands <json>` loads brands when an instance is set up. `neutral` is the
  built-in look and cannot be a label.
- **Which brand applies is decided by code or the person, never by a model:** exactly one brand
  among the object's context labels is preselected; with none or several the person picks. The
  person can always change the choice before downloading.
- **Perculasoft from KiGis, once:** "Werte aus KiGis übernehmen" calls `mandant_ci_abrufen`
  (must be classified *read*) on the person's click and only fills the form; nothing is saved
  before "Speichern" and there is no live coupling. The logo is uploaded, not fetched from the
  link KiGis offers.
- **One document model between text and file** (`jeeves.documents.model`, JSON schema,
  version 1): headings (3 levels), paragraphs, lists (2 levels), tables, quotes, code and page
  breaks; text as runs with bold, italic, code and a link. Only `https://` survives as a link
  target. Control characters are dropped. A later skill (stage D2) will deliver this structure;
  the parser of its result never raises.
- **Markdown needs no model** (`jeeves.documents.markdown`): Jeeves' reports are Markdown already.
  A table larger than the model allows stays whole as text; code never cuts content.
- **Code renders** (`jeeves.documents.word`, `python-docx`, no LibreOffice): A4, styles, title
  block with logo, header from page 2, footer with the brand's lines and page numbers. Document
  text is always a plain run: it never becomes a field code, formula or HTML. The only fields are
  the page numbers this code writes.
- **Stage D1 in the app:** "Word" next to the downloads of a research report and at a matter's
  "Stand" (summary plus open points). Files are built on the click and not stored: building them
  is deterministic and costs nothing, so a stored copy would only be a second truth. When a model
  takes part (stage D2), results are stored with their origin.
- **Layer:** `jeeves.documents` sits with `context` and `memory`; flows and the brand choice live
  only in `jeeves.orchestration.office`.

Rejected: a model writing the file or code for it (not reproducible, not checkable); a live
reading of the KiGis CI on every document (a page view would call KiGis); brands as repository
files (would carry instance data such as ISARtec into the public repository); embedding fonts
(file size, licences; the page names safe fonts instead).

## Consequences

- New dependency `python-docx`; `openpyxl` (Excel, D4) is already there.
- Next stages, each on Christian's go: D2 letters as Word (private design, Perculasoft business
  letters) and a structuring skill for TXT/HTML uploads, optional `.dotx` templates; D3
  PowerPoint; D4 Excel.
- Contract tests: `jeeves.documents.tests` (text never becomes a field, formula or foreign link;
  numbered lists restart) and `jeeves.orchestration.test_office` (Markdown to Word without a model
  call; the brand comes from the label or the person).
