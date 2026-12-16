# ADR 0095: One global search over every area, questions searched by what they are about

- Status: Accepted
- Date: 2026-12-15
- Refines: ADR 0056, ADR 0064

## Context

Christian: "Wir haben keine (globale) Suche", with the example "Was habe ich mit der Allianz zu
tun?". Two gaps:

- The only search was the context page (ADR 0056, under "Kontext"). It searches the index
  (mail, files, Outline) but not his own things in the app: todos, matters, support cases, web
  researches, confirmed facts. And it is two clicks away.
- A question found nothing by keyword. PostgreSQL's German stopwords drop "was", "habe",
  "ich", "mit", "der", "zu", but keep "tun": `websearch_to_tsquery` became
  `'allianz' & 'tun'` and no chunk matched. The literal leg ran only up to four words. What was
  left was the vector search on the whole sentence, which ranks such a hit below 90 % at best
  and never as "wörtlich".

## Decision

- **What a query is about is decided by code** (`jeeves.context.query.focus_terms`): the query
  words without a fixed list of German (and a few English) question and filler words; a query
  of filler words only keeps its words. The full-text and literal legs of
  `jeeves.context.search` use these terms; the vector leg keeps the whole sentence (its
  meaning). A query that uses search syntax (quotes, `-word`, `or`) goes to the full-text leg as
  typed. "Wörtlich" (ADR 0064) means all focus terms stand in the text. This applies to every
  caller of the context search (context page, matters, MCP `search_context`).
- **One search field in the header** on every page (key `/`), on the phone inside the opened
  menu. It leads to `/suche/`, which lists the hits grouped by area, read only
  (`jeeves.orchestration.search`):
  - context sources through `search_sources`, strong hits only, weak ones counted, with a link to
    the context page for filters and the full list;
  - matters by title or notes, and matters that hold one of the strong source hits ("Enthält …");
  - todos, support cases and researches by `icontains` on their text fields (they have no
    embeddings), more terms first, a term in the title counting double, then newest;
  - confirmed facts through `jeeves.memory.search_facts`, by term or by cosine similarity of the
    whole query (`JEEVES_GLOBAL_SEARCH_FACT_SIMILARITY`, default 0.55, estimated).
  Every area is limited to `JEEVES_GLOBAL_SEARCH_PER_AREA` (default 5). Only the person's own
  rows are searched (`on_behalf_of`).
- **MCP `search_everything`** returns the same groups for the Claude chat, so a question like the
  example gets everything Jeeves holds in one call.
- **No answer in sentences on the page.** The search calls no model. The answer with sources is
  the role of the Claude chat with the Jeeves connector (no second chat, ADR 0033).

## Consequences

- A question finds its subject literally; a keyword search behaves as before, except that
  filler words in it no longer count (searching for "die Post" looks for "post").
- The stopword list is a short constant; a missing word costs a keyword hit at worst, a wrongly
  listed one loses a search term. It is changed in code with a test.
- Proposals, notices and the audit log are not searched: they are steps, not things to find.
  Mails a proposal is about are found as sources.
- Rejected: a model that rewrites the question into keywords (a model call per search, cost and
  latency for something a word list does), and searching everything on the context page (it is
  the index view with its filters; the global page is the entry point).
