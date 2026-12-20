# ADR 0111: Long web pages as excerpts, and texts the case worker writes for copying

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0087, ADR 0101, ADR 0109

## Context

The first real case with web search (a Shapr3D subscription, 20.12.) found the answer only
half. The vendor's terms page was read twice and both times the clause that mattered
("6. Cancellations and refunds") was missing: `fetch_page` cut every page after 12,000
characters, and terms of service put that clause far down. The same page came in under two
addresses. And the case ended without a step Christian could use: the next move was an online
support ticket, and the case worker can only propose mails and issues, so it put the ticket
text into its summary.

## Decision

- **Pages are read whole, prompts get excerpts.** `fetch_page` reads up to
  `JEEVES_WEB_PAGE_MAX_CHARS` (now 150,000). How much of a page goes into a prompt is decided by
  `jeeves.skills.web_sources`: a page longer than `JEEVES_WEB_PAGE_PROMPT_CHARS` (14,000) goes
  in as its beginning plus the blocks (paragraphs) with the most of the round's search terms
  (stems from question, focus and queries), each with the block before it (often its heading),
  in page order, gaps marked "[…]", and a note that the page was shortened. Code only, no model;
  a page without matching blocks keeps its beginning, as before. The tool's schema does not
  change, so it needs no new classification.
- **A page once per task.** Search hits whose addresses differ only in `www.`, a trailing slash,
  tracking parameters or a fragment are one ledger entry. A fetched page that ends (after
  redirects, `WebSource.final_url`) at a page already read in the task is recorded as refused
  with `duplicate` and adds no section. Model-written URLs still only match ledger entries.
- **`draft-text`**: a skill (category A, no actions, never offered) that writes a ready-to-copy
  text from `purpose` and `content` the case worker hands over: an online form, a ticket, a
  chat message. Its result (title, where, subject, text) stays on the run; nothing leaves
  Jeeves. The case worker may use it; the case file shows each text in a read-only field with a
  copy button (`copy.js`), escaped like all model text.

## Consequences

- The clause a research is looking for reaches the model even on long legal pages, at the same
  prompt size as before.
- Fetching whole pages costs a little more time and memory per fetch, within the byte limit.
- A case whose next step is outside Jeeves' reach ends with a text Christian pastes himself,
  instead of a paragraph in the summary.
