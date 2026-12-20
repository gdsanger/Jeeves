# ADR 0124: Quick capture on a phone goes through one entry and the existing flows

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0024, ADR 0042, ADR 0065, ADR 0084
- Issue: #130 (J15)

## Context

Capturing on the go meant three places: the todo field (text only), the dock upload on the
home page (one file, desktop-shaped) and the matter page. A dropped connection on a phone led
to a second todo when the person tapped "send" again. Text and links could be shared to the
todo page, files not at all.

## Decision

- **One entry, no new store.** `/erfassen/` (header button "Erfassen" on every page, key `n`
  on the desktop) takes text, photos and files, a link, and the choice task / note / matter.
  `jeeves.orchestration.capture` hands everything to the existing flows: a task through
  `todos.capture`, files the usual upload way (store, index, `upload.received`), a note as a
  small Markdown file stored and indexed the same way, a matter (picked or new) through
  `matters` (`add_files`, `attach`).
- **One capture, one item.** The form carries a `capture_id` made when it is shown. The
  browser keeps an unsent draft with its id; after an interrupted submission the page restores
  it, and sending again reuses the id. `Capture` is unique per person and id and is claimed in
  the transaction that creates the item, so a retry returns the first result.
- **Inferred values are proposals.** Code (no model) reads "heute", "morgen", weekdays,
  "dd.mm." and "@Name"/"mit Name"; the page shows them in editable fields and stops updating
  them once the person changes one. Only what is sent counts.
- **Dictation, no recording.** Dictation uses the device keyboard's microphone. Jeeves offers no
  in-app recording: that would need a transcription provider, its cost per minute and a
  retention rule for audio, decided and documented first. A denied microphone therefore never
  affects text entry.
- **Share target.** Text and links shared from other apps open the capture page (GET). Files
  are shared only with `JEEVES_SHARE_FILES=true` (default off) after testing on the actual
  phones: the manifest then posts multipart to `/erfassen/teilen/`, which stores the files and
  shows them on the form; nothing is created before the person sends it. That endpoint takes
  no CSRF token because the operating system cannot send one; it is login-only and creates no
  item.

## Alternatives considered

- Not a new "note" model: a note is a source in the context like every other text, so search,
  matters and skills see it without a second path.
- Not deduplicating by text: the same words twice can be meant twice; only the capture id
  says "this is a retry".
- Not in-app audio now, for the reasons above.

## Consequences

- A new header button; the PWA shortcut and the text share target point to `/erfassen/`.
- The share target for files needs the setting and a manual test per device before use.
