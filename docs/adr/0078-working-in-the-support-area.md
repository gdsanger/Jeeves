# ADR 0078: Working in the support area: cases without a source, follow-ups, answer as mail

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0057 (support cases), ADR 0074 (mail from the chat), ADR 0033 (MCP server)

## Context

ADR 0057 started a support case only by a click on a source (a mail, an upload, an Outline
document). The page `/support/` listed the cases, but nothing could be started there. Christian
wants the support area to be where he works: many questions to answer, issues to work out and
support analyses with Claude Code. Questions often reach him by phone, chat or as a screenshot,
not as a mail Jeeves has; and a first draft is rarely the last word: he wants to ask back and
have the drafts changed, at the case.

## Decision

**A case needs no source.** On `/support/` the person types or pastes the question or problem
(`SupportCase.request_text`, never changed afterwards) and may add:
- the product (a list of the product names the support rules know; empty means the skill
  estimates it). A product the person named stays, whatever the model says;
- up to five files (screenshots, logs, the customer's mail). They are stored and indexed like
  every upload (`jeeves.storage`, `index_upload`, vision for images); no `upload.received`
  event, so no upload suggestions are offered for them;
- a matter (`<matter>` section) and an Agira item number as reference (new context source
  `agira_item`, read with Agira's `get_item`, classified *read*).

The case's title is the first line of the request, taken by code. The same skill
`support-case` works it out; its input schema now takes `request`, `product`, `upload_urns`,
`matter_urn` and `agira_item` besides `source_urn` (one of `source_urn` or `request` is
required). All references are the person's; a model never chooses one. The runner gives each
further upload its own `<file>` section and attaches images or PDFs that have no text yet.

**Follow-ups at the case.** Under "Rückfragen" the person asks a question or a change ("Ist das
bei Version 5 auch so?", "Schreib die Antwort förmlicher."). `support.ask` stores the question
(`SupportCaseMessage`, role person) and queues the skill again with `follow_up`, the last ten
turns (`conversation`) and the drafts as they stand (`drafts`, including the code research
result as Markdown). The skill's new result field `reply` is the answer to the person, stored as
a message of role Jeeves; its drafts replace the case's drafts, because the person asked for the
revision and the model started from the person's edited text. An edit made after the question was
queued still wins (as in ADR 0042). A failed follow-up leaves the case worked out and says so in
the conversation.

**"Neu ausarbeiten" never replaces edits.** Until now an edit before a re-analysis was
overwritten, although the page promised otherwise: the check compared the edit with the new
task's creation time. Now a first analysis or a re-analysis keeps all drafts once the person
edited the case; only a follow-up revises them.

**The answer of a case without a mail goes out as a new mail.** "Antwort als Mail vorschlagen"
asks for the mailbox (the senders of ADR 0074), the recipient and the subject, all typed or
picked by the person, and calls `outgoing_mail.propose(kind="new")`: one category C proposal,
sent once after approval. A case from a mail keeps the Outlook draft to the sender of ADR 0057.

**A follow-up research builds on the previous one.** The text the code research gets now
includes the request and the result of the previous research; the person sharpens the question
and starts it again. The research stays read-only and capped (ADR 0057).

**A work list.** `/support/` shows the form, then "In Arbeit" (analysis or research running),
"Wartet auf dich" (worked out or failed) and the closed cases, each with its origin and its
booked model costs (`support.costs_by_case`), plus the sum of the open cases. Pages of a case
that is being worked on refresh themselves (htmx polling, as in the Studio).

**The same from the Claude chat.** The Jeeves MCP server offers `create_support_case`,
`list_support_cases`, `get_support_case`, `ask_support_case`, `update_support_case` (store
drafts refined with Christian in the chat) and `research_support_case`. Cases from the chat carry
origin `chat`. Proposing the issue or the answer, and approving anything, stay in the app; the
chat can already propose a mail with `propose_mail`.

## Alternatives

- Not a second skill for follow-ups, because the follow-up needs the same sections, schema and
  rules as the first analysis; one skill keeps them in step.
- Not a free chat with Jeeves in the app, because the conversation is bound to one case and
  every answer must land in the case's drafts; a general chat stays the Claude chat with the MCP
  connector (ADR 0057, F43).
- Not storing the typed request as a context source, because Christian's support notes would
  then show up as search hits everywhere; the attached files are indexed, the request is not.
- Not letting a follow-up only suggest new drafts next to the old ones, because the person asked
  for the change; keeping both would leave him to merge by hand. An edit after the question still
  wins.
- Not creating the Agira issue or sending the answer from the chat, because approval happens only
  in the app (ADR 0033).
- Not resuming the earlier Agent SDK session for a follow-up research, because a new session on a
  fresh clone with the previous result in its prompt is cheaper to reason about and keeps the
  one-session-per-job rule.

## Consequences

- Migration `jeeves_orchestration.0018`: `SupportCase.origin`, `request_text`, `upload_urns`,
  `matter_urn`, `agira_item`, `source_urn` may be empty; new model `SupportCaseMessage`.
- The skill `support-case` gets a larger token and cost cap (8000 tokens, 0.40 €) because a
  follow-up carries the drafts.
- The input schema now accepts Outline documents (`outline:document:…`) as `source_urn`; the
  old pattern only allowed `jeeves:` URNs, so "Support ausarbeiten" on an Outline document failed
  input validation. The search context source reads their text too.
- Setup: for "Antwort als Mail" the M365 tool `send_mail` must be classified *write* (as for
  ADR 0074); for the Agira reference `get_item` *read* (already needed by ADR 0057).
