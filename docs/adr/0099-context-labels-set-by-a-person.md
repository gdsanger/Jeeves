# ADR 0099: A person sets a source's context labels, and they stay

- Status: Accepted
- Date: 2026-12-16
- Refines: ADR 0021, ADR 0034, ADR 0056, ADR 0060

## Context

A source's context labels (`privat`, `perculasoft`, `gds`, …) are set by code: a mail takes the
labels of the mailbox it arrived in (ADR 0034), an Outline document those of its sync. That is
right almost always and wrong exactly when Christian forwards something private to a business
mailbox: "WG: Aktenzeichen FAD 142191 – Zahlung über 188,50 € veranlasst", sent from his private
address to `kigis@perculasoft.de`, came in as `perculasoft`. The source page showed the label and
offered no way to change it; "Falsch eingeordnet?" (ADR 0060) corrects the skill, not the label.
A wrong label is not cosmetic: the search filter, the brand of "Als Word" (ADR 0089), the facts
a run gets (ADR 0050) and the labels of a new butler run follow it.

## Decision

- **The source page offers "Kontext-Etikett ändern"**: the labels as a comma-separated field,
  with the labels already in use (index and mailboxes) to pick from. Code cleans them (lower case,
  single spaces, no duplicates, at most 10 of 40 characters) and stores them on the source
  (`context.set_contexts`, through `jeeves.orchestration.sources.set_contexts`), audited as
  `context.source_labels_set` with the labels before and after.
- **A person's labels stay.** `Source.contexts_set_at` marks them; from then on `index_text`
  keeps them whatever its caller derived (mail intake, a restored mail, Outline sync, an upload
  read again). Text and chunks are not touched by the change itself.
- **Work on the source runs under them.** "Neu analysieren" starts the butler with the
  person's labels instead of the mailbox's; "Falsch eingeordnet?" runs its skill under them
  (`context.person_contexts`). Earlier runs, proposals and the Outlook categories stay as they
  were: nothing is undone.
- **Learning is opt-in, as a fact.** Next to the labels stands a sentence built by code
  ("Mails von <sender> an <mailbox> wie „<subject>“ gehören zum Kontext [deine Wahl].") that the
  person edits; only with the tick "Als Fakt merken" it becomes a confirmed fact (`add_fact`),
  `[deine Wahl]` replaced by the saved labels. The fact carries the labels before and after, so
  it reaches runs under the mailbox's label as well as under the corrected one.

## Rejected

- **Not a rule that relabels future mail by sender**, because a forward from Christian's own
  address is private one time and business the next; a rule from one correction would guess.
  If a pattern shows up, it becomes a declared mapping in code, not a learned one.
- **Not a fact that sets labels**, because memory influences proposals and tone, never targets or
  labels (CLAUDE.md); labels stay code's or the person's.
- **Not on the mail's attachments too**, because a stored file is shared by every mail that
  carried it (ADR 0072); its labels are set on its own page.

## Consequences

- One migration (`Source.contexts_set_at`). A removed and restored source starts again with the
  labels code derives.
