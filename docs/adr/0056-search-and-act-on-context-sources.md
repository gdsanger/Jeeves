# ADR 0056: Search the context and act on one source

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0021, ADR 0027, ADR 0028, ADR 0034, ADR 0035, ADR 0055

## Context

A DHL "Einlieferungsbeleg" arrived by mail. The mail butler rightly did nothing with it, and the
mail sits in the context index. In the app Christian could neither find it again nor see what
was stored nor get to the original. The context page had a bare search box over chunks and a
list of the last 30 sources. He also wants to act on what he finds: pass it on, answer it by mail
or letter, ask Jeeves what to do, let Jeeves look again with today's context, take it out of the
context.

## Decision

- **Search** (`/kontext/`): hybrid search as before (ADR 0028), but grouped per source with its
  best passages, filtered by kind (mail, upload, Outline, todo) and context label; without a
  query a paged list of sources with the same filters. `jeeves.context.search_sources`, `facets`
  and `sources` serve it; nothing new is stored.
- **Source page** (`/kontext/quelle/<urn>/`): metadata, the full indexed text (the chunk overlap
  removed by code), a mail's attachments as stored files, and what Jeeves did with the source
  (tasks, the butler's summary, proposals). "Original" opens a mail in Outlook on the web, an
  Outline document at its URL, an upload as the stored file. The mail's link is read from Graph
  on the click (never on a page view); if the stored id no longer resolves, the mail is looked up
  by its internet message id.
- **Actions** live in `jeeves.orchestration.sources`. Inputs are built by code from the source;
  the text reaches a skill only in its own section (`<mail>`, `<file>`, or the new `<source>` for
  any other source, e.g. an Outline document). Every write is a skill proposal in category C, and
  every write to Outlook is a draft; nothing is sent by Jeeves.
  - *Reply* (mail): `mail-reply-draft`, saved as a draft in the mail's thread through the new
    tool `draft_reply` (`createReply`, body `comment` only). The existing `draft-mail-reply`,
    which sends after approval, stays for the mail butler.
  - *Forward* (mail): `forward-mail`, the original with its attachments to one recipient the
    person typed, through the new tool `forward_mail` (`createForward`, exactly one recipient).
  - *Share or answer by mail* (upload, Outline): `source-mail` (`draft_mail`, ADR 0055) or, with
    the file attached, `source-mail-with-file` through the new tool `draft_mail_with_file`. The
    file is a `file` argument (ADR 0034), read only when the action runs; one file, at most
    `JEEVES_MAIL_ATTACHMENT_MAX_BYTES` (3 MB, inline in one Graph request).
  - *Letter*: `source-letter` drafts recipient block, subject and text, privately or for
    Perculasoft. It has no actions: the text is shown on the source page; letterhead and sending
    happen outside Jeeves.
  - *Recommendation*: `source-advice` returns a short summary and picks at most three options from
    a list code offers for the source's kind (`OPTIONS`, `KIND_OPTIONS`), "nothing" (keep as proof)
    included. Unknown or repeated keys are dropped by code. The page shows the options as links to
    the actions; nothing runs before a click (ADR 0027). For uploads, "Skills anbieten" uses the
    existing upload offers.
  - *Analyse again* (mail): the mail butler runs again for the mail's event, origin `user`, with
    today's context and memory; its proposals go through approval as before.
  - *Todo*: a Jeeves todo naming the source; its qualification finds the source through search.
  - *Remove from the context*: the source (for a mail also its attachments) leaves the index; the
    `Source` row stays as a tombstone (`status=removed`, `removed_at`) that `index_text` and
    `index_upload` do not refill, so the Outline sync or a repeated upload does not bring it back.
    The mail in Outlook, the Outline document and the stored file are untouched. "Wieder
    aufnehmen" lifts the tombstone: a mail is fetched again (its event exists, so no new butler
    run), an upload is read again, an Outline document returns with the next full sync.
- `WRITE_ALLOW_LIST` gains exactly: `POST …/messages/{id}/createForward` with `comment` and one
  recipient, `POST …/messages/{id}/createReply` with `comment` only, and on the existing draft
  an optional `attachments` list with exactly one `fileAttachment`. `/forward`, `/replyAll`,
  `createReplyAll`, `/send` and `sendMail` stay refused (contract tests).

Not chosen: a chat inside Jeeves for research (the Claude chat with the "Angerlabs MCP"
connector already searches and reads the context, with Research); sending replies or forwards
after approval (a draft keeps the last look in Outlook, as in ADR 0055); attaching more than one
file or large files through an upload session (not needed for receipts and letters; can follow);
a letter as Word document in Jeeves (the "Brief privat" skill in Claude does that from the text);
deleting the original from Outlook or storage from this page (removing from the context is
reversible and says what it does); retention periods (see below, a proposal only).

## Consequences

- Setup per Microsoft 365 connection: "Werkzeuge abgleichen", then classify `forward_mail`,
  `draft_reply` and `draft_mail_with_file` as writes. `Mail.ReadWrite` (already granted for
  categories and drafts) covers them; `webLink` needs only `Mail.Read`.
- The skills `forward-mail`, `mail-reply-draft`, `source-mail`, `source-mail-with-file`,
  `source-letter` and `source-advice` are new; rules may restrict them like any other skill.
- A removed source is invisible to search, skills and MCP `read_source`; memory facts proposed
  from it earlier stay until a person retires them.
