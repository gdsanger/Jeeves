# ADR 0147: Dated notes on a matter; files stand at the date of their document

- Status: Proposed
- Date: 2026-12-31
- Extends: ADR 0065 (matters), ADR 0047 (vision), ADR 0061/0145 (archive)

## Context

A matter's timeline showed only things Jeeves holds. A phone call or something Christian did
himself leaves no mail or document, so it was missing, for him and for the skills. The one
"Notizen" field of a matter has no date.

Files stood at the moment of their upload. An invoice from August uploaded in December appeared
in December. The archive skill already read the document's date, but only for archived files and
only into the archive entry.

## Decision

- **Dated notes** (`MatterNote`): kind (note, call, conversation, action), text, day and an
  optional time. Written, edited and deleted by the person on the matter. In the timeline they
  stand at their date; in the `<matter>` section they are `<note>` blocks between the items; the
  global search finds the matter by them; the chat and the MCP server read them.
- **Document date** (`Source.document_date` with who read it). From strongest to weakest: the
  person, the archive skill, the vision reading (`read-image` now returns `document_date`), code
  on the text (`jeeves.context.document_dates`). A weaker reader never replaces a stronger one.
- Code reads a date from the text only where it is named as the document's date or stands as in
  a letter head, and never one after the upload day. Without a date the upload counts as before.
- The timeline shows the document's day without a time and says when the file was uploaded. The
  person corrects or clears the date on the source page; that stays.
- `read_document_dates` dates the stock in the deploy, without a model.

## Consequences

- Skills on a matter see files in the order of the documents, not of the uploads.
- "The newest file" for a skill on one file stays the last one uploaded.
- A PDF with a text layer whose date is not recognisable by code keeps the upload day until it
  is archived or the person sets the date.

## Rejected

- Not a note as an uploaded text file, because it could not be edited or dated and would offer
  itself everywhere as a document.
- Not a model call per upload for the date, because the text names it in most documents and the
  person can correct the rest.
- Not the first date in the text, because due dates and dates of birth would win.
