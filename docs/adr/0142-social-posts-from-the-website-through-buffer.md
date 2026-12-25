# ADR 0142: Social posts from the own website are suggested by Jeeves and published through Buffer

- Status: Proposed
- Date: 2026-12-23
- Refines: ADR 0018, ADR 0087

## Context

Christian wants a LinkedIn post about an article of his website every few days, without having to
think of it, and never without his approval. LinkedIn offers a self-serve API for the own profile
(`w_member_social`), but its API terms (3.1, item 26) forbid using it "to automate posting", it
needs an own LinkedIn app, and tokens end after 60 days without a refresh. Buffer publishes to
personal profiles, its free plan includes the API, an MCP server and three channels. On the same
day he asked for Facebook and Instagram in parallel, with images.

## Decision

- **Through Buffer**, as an ordinary MCP connection (slug `buffer`) behind the tool gate:
  `create_post` classified *write*, `get_account` and `list_channels` *read*. No own client
  of a network. Christian chose this on 2026-12-23.
- **Only in `jeeves.orchestration.social_posts`.** Code reads the list of articles the person entered
  (`llms.txt`), keeps links to the same host, and draws one at random
  that was not used yet. Used are articles suggested before, whatever became of it, and those the
  person marked as posted by hand. Nothing is repeated on its own: when all are used the page says
  so and the list is read again every day. (Until the evening of 2026-12-23: newest first, then
  the one suggested longest ago; Christian prefers chance without repetition.)
- **The person can pick instead.** On a click the page reads the same list and offers its entries,
  with an optional hint for the text (say, introducing a project to readers who do not know it).
  Code accepts only an address that stands in the list at that moment; the hint is a task input
  and reaches the texts only, never channel, link or image. A used article can be picked
  again. An unclear social post is not run again from its proposal (ADR 0075): that run
  would belong to no post, and a new suggestion does the same.
- **Random gap** of 5 to 9 days (settings), counted from the person's decision; one open post at a
  time; nothing while paused; a failed run is tried again the next day.
- **The skill `social-post` writes nothing.** It returns one text per network and reads the article through the context source
  `web_article`, whose address comes from the task's own inputs. This is the one page read outside
  the research ledger of ADR 0087; the rule behind it holds: code picks the address from a page the
  person entered, no model names it, and a redirect to another host is refused. As a skill that
  reads the web it gets no memory and may not declare actions.
- **Code builds one proposal with one action per network**: addresses in the model's text are
  removed, link (Instagram: only the name of the website, links there cannot be clicked) and
  hashtags are added; channel, link and image are targets. Category C, fixed. On the proposal
  page the person edits each text and leaves networks out; approving posts exactly what is left,
  once. "Nur als Entwurf" sets `saveToDraft`, so the way can be tried without publishing.
- **Into Buffer's queue, not out at once** (`mode: addToQueue`, Christian, 2026-12-25; before:
  `shareNow`). Buffer has its own logic for good slots per channel and plans by the person's
  posting schedule, so Jeeves decides only what is posted and when it is suggested. Approving
  sets the mode, so a proposal made before this change is queued as well.
- **Links say where a visitor came from**: code adds `utm_source` (network), `utm_medium=social`
  and `utm_campaign` (the article's path) to the link in the text and to the preview, so the
  website's own statistics (Umami) can count visits per post later. Instagram has no link.
  Reading the statistics is not part of this.
- **Independent actions.** Execution used to stop at the first failure. These actions carry
  `independent`, set by code only: a post one network refuses does not hold back the others. A
  refused post is still never retried, and the proposal counts as failed.
- **Images come from the article page**: its `og:image` entries, which `fetch_page` now returns
  (`images`, nothing is downloaded). Same host, JPEG or PNG. LinkedIn and Facebook show the first
  as link preview (Buffer takes either a link or an image); Instagram gets the one closest to 4:5
  between 0.75 and 1.91. Without one there is no Instagram post. Rejected: Canva from Jeeves,
  because it needs an own Canva app, a paid plan for autofill and a brand template, while the
  website gets an image per article anyway.

## Consequences

- Buffer publishes asynchronously; "Ausgeführt" means Buffer took the posts. If a network refuses
  one later, Buffer tells the person, Jeeves does not know.
- Buffer refuses Jeeves' dynamic client registration (`invalid_client_metadata`), so the
  connection uses an API key as bearer token; it lasts at most a year.
- The LinkedIn channel has to be reconnected in Buffer about every 60 days; Instagram publishes
  automatically only for a business or creator account.
- Every suggestion makes up to three writes against the daily limit of the `buffer` connection.
- The shapes of Buffer's answers are not documented for MCP; the channel list is found by its
  fields in the structured part and in every text, and a channel id can be typed in instead. An
  answer that cannot be read is reported with its shape (field names, no values), never as "no
  channels". Buffer's API takes an image by `url`; that its
  MCP tool does too is not confirmed yet and shows with the first draft.
