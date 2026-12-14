# ADR 0071: Uploaded mail files (.eml, .msg) are read into the context by code

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0024, ADR 0034, ADR 0066

## Context

An uploaded `AW- Verrechnungen Crypto.eml` (890 KB) showed "Kein Text" on the sources page,
while mails from the mailbox sync and an XLSX next to it were indexed. Text extraction knew
PDF, spreadsheets and plain text formats; a mail saved from Outlook or another client
(`.eml`, or Outlook's own `.msg`) was stored but neither searchable nor readable for skills.
Such files reach Jeeves when a mail is not in a synced mailbox (another account, an old
archive, a mail someone forwarded as a file).

## Decision

- **Code reads mail files** in `jeeves.context.mailfiles`, without a model: `.eml` with the
  standard library's parser, `.msg` (an OLE compound file) with `olefile`, reading only the
  named MAPI properties (subject, sender, recipients, submit time, plain and HTML body,
  attachments). The file name decides before the content type, case-insensitively, because
  browsers often send `application/octet-stream`.
- **One text per file:** a header block (`Betreff`, `Von`, `An`, `Cc`, `Datum` in
  Europe/Berlin; Bcc is never shown), then the body (the plain part if there is one, else the
  HTML part as text through the same converter as synced mails), then one section
  `## Anhang: <name>` per attachment.
- **Attachments are read by the existing extractors** (`jeeves.context.extraction`): PDF text
  layer, spreadsheets (ADR 0066), text formats and a mail inside the mail. An attachment
  without readable text (image, Word file) is named with a note; a broken one gets a note with
  its reason and never hides the mail. Inline images of an HTML body (signature logos) are
  skipped.
- **Attachments stay inside the file's source**, they are not stored as uploads of their own.
- **Limits**, each stated in the text: 20 attachments, mails nested at most two deep,
  400,000 characters in all. A file that is no mail (empty, not an OLE file) becomes `failed`
  with `mail_unreadable`.
- **Existing files are read again in the deploy:** `reextract_uploads` (ADR 0066) now picks
  every upload whose format code reads (`extraction.readable_by_code`), spreadsheets and mail
  files; keywords at once, embeddings by the reindex job.
- The text of an uploaded mail file reaches a skill like any file: in its `<file>` section, as
  data. It is no `mail.received` event and starts no mail butler run; mail still enters only
  through `jeeves.orchestration.mail` (ADR 0034).

## Consequences

- Uploaded mails are found by sender, subject, body and attachment text. Skills on the upload
  get the whole mail as file text.
- One small dependency: olefile (BSD).
- An RTF-only `.msg` body (very old Outlook) is not read; the header and attachments still are.
- Images inside an uploaded mail are not read by vision; only the mail file is one source.

## Alternatives not chosen

- Not storing each attachment as an upload of its own (as `ingest_mail` does for synced
  mails), because the extraction would then write, a re-extraction in the deploy would create
  uploads, and the person uploaded one file, not several. The price: an image attachment is
  not read by vision.
- Not `extract-msg` for `.msg`, because it is GPL-licensed and pulls in RTF and HTML parsers
  for more than the few properties needed here.
- Not treating an uploaded mail as a received mail (`mail.received`), because a file has no
  mailbox, no Graph id and no connection to act on; replies and categories would have no
  target.
