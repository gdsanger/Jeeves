# ADR 0046: Reading images and scans with vision

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0016, ADR 0022, ADR 0028

## Context

Uploads were indexed from their text layer only (ADR 0028). A photo of a receipt, a screenshot or
a scanned PDF ended as "Kein Text": not searchable, and every skill that got the upload saw
"(Kein lesbarer Text in der Datei.)". The trigger was a fuel receipt photographed on the phone
that is needed for a travel-expense claim. Claude reads images and PDFs directly, so no local
OCR is needed.

## Decision

- **The gateway carries attachments.** A `Message` may hold `Attachment`s (media type plus
  bytes). Only images (`image/jpeg|png|gif|webp`) and PDFs are accepted; anything else is
  refused before price, budget or provider are touched. The Anthropic provider sends them as
  `image`/`document` blocks before the text. Cost, budget and the call ledger work as for every
  call; attachments are never stored or logged.
- **Files are prepared by `jeeves.context.visual`, without a model.** Images are turned upright
  (EXIF), scaled down to a long edge of `JEEVES_VISION_MAX_EDGE` (1568 px, what the model works
  with anyway) and sent as JPEG; transparency becomes white. PDFs go as they are, up to
  `JEEVES_VISION_MAX_PDF_PAGES` pages (default 20). HEIC and other formats Pillow cannot decode
  are not sent.
- **Reading is a skill.** After indexing, an upload that is an image, or a PDF without a text
  layer, queues the skill `JEEVES_VISION_SKILL` (`read-image`, category A, AI-first) as an
  autonomous task (origin event, held while the emergency stop is on). Provider, model and
  effort live in the skill (F39); it starts with Claude Sonnet 5.5 at low effort, about one
  cent per photo. The skill declares `vision: true`, writes nothing and returns a short German
  description, a faithful transcription and a rough document type.
- **Code indexes the result.** `jeeves.orchestration.vision.apply_reading` hands it to
  `jeeves.context.index_reading`: "Bildbeschreibung: …" plus "Erkannter Text: …" become the
  upload's text, marked `read_by: vision` in the source's metadata. From then on search, MCP
  `read_source` and the `<file>` section of every skill see it. A re-upload of the same
  (content-addressed) file keeps it; vision runs once per file.
- **Other skills see the image while there is no text.** The runner attaches the uploaded image
  or PDF to any skill run whose upload has no text yet (so an instruction given with the upload
  works before the reading has finished), and always for skills with `vision: true`.
- **Suggestions are ranked again** once the reading is indexed, with the text.
- A failed, unclear or impossible reading leaves the upload at "Kein Text" with a reason
  (`vision_unclear`, `vision_error`, `vision_unsupported`, …). No automatic retry. Reading
  tasks are helper runs and, like ranking, do not count as cases for the degree of autonomy.

## Alternatives not chosen

- Local OCR (Tesseract): one more system dependency on the box, weak on photos and receipts, and
  no description; Christian decided against local models (F27).
- Reading inside every skill run instead of once: each skill would pay for the image again and
  search would still not find it.
- Sending the original photo: several megabytes per request for the same result; the model
  scales it down anyway.

## Consequences

- Photos, screenshots and scans become searchable context. Costs show under the skill
  `read-image` in the AI ledger.
- A skill that needs to look at the original (layout, stamps, signatures) declares
  `vision: true`.
- Getting a receipt to its destination (an expense claim) is a separate skill with a declared
  action, a rule and approval, not part of this decision.
