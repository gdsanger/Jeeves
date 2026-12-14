# ADR 0064: The search page shows a relevance per hit

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0028, ADR 0056

## Context

The search page (ADR 0056) listed up to 20 sources in the order of the hybrid search's rank
fusion (RRF), without any sign of how well each one matched. A search for a document number
("RE0061") showed the account statement that names it next to Outline documents such as
"Datenmodell" that have nothing to do with it. Two causes were found in the search itself:

- The keyword leg filtered on `ts_rank > 0`. PostgreSQL gives a chunk that does not match
  `1e-20`, not 0, so every chunk in the pool counted as a keyword hit and earned rank-fusion
  points.
- The German text parser keeps `Rechnung_RE0061_03.11.2026.pdf` (and URLs) as one token, so a
  document number inside a file name was found only by meaning, if at all.

An RRF value says nothing to a person: it depends on the rank in each list, not on how close a
text is.

## Decision

- **Keyword hits are matches.** The full-text leg filters on the match (`@@`) and only orders
  by `ts_rank`.
- **A literal leg** joins the hybrid search for short queries (up to four words): chunks that
  contain every word as a substring, case folded. It counts like a keyword hit.
- `Hit` carries the cosine **similarity** (when the vector leg found it) and whether it was a
  **keyword** hit. `search` keeps its RRF order; skills and the MCP tool get the cleaner
  results without a change of contract.
- **Relevance is computed by code** (`jeeves.context.service.relevance`), never by a model,
  in percent:
  - the similarity is stretched between `JEEVES_SEARCH_SIMILARITY_FLOOR` (0 %) and
    `JEEVES_SEARCH_SIMILARITY_CEILING` (100 %), starting values 0.35 / 0.75 for BGE-M3;
  - **wörtlich** (every query word stands in the title or the passage): 90–100 %;
  - **Stichwort** (keyword or literal hit without all words in the passage): 50–85 %;
  - **ähnlich** (only the vector search found it): 0–85 %, so it always ranks below a literal hit.
- `search_sources` rates every passage, a source counts with its best one, sources are sorted
  by relevance (RRF breaks ties) and passages are shown best first.
- The page shows a bar, the percentage and the kind of match per hit; the similarity is in the
  tooltip. Hits below `JEEVES_SEARCH_WEAK_BELOW` (40 %) are folded into "schwache Treffer",
  opened by default only when nothing stronger was found. The count in the heading counts the
  strong hits.

## Consequences

- Floor, ceiling and the weak line are environment settings, so they can be tuned to real
  similarities without a release.
- The literal leg is a substring scan over the chunks; at today's size (thousands of chunks)
  that is cheap. A trigram index is the next step if it ever is not.

## Alternatives not chosen

- Not the RRF value as a percentage, because it measures ranks, not closeness, and the best
  hit would always read as "100 %" however poor it is.
- Not a model judging relevance (re-ranking), because it costs a call per search and its
  number would not be reproducible.
- Not hiding weak hits entirely, because a search for a meaning ("Mail vom Vermieter wegen
  Heizung") may only have similar hits, and they must stay reachable.
- Not a different text parser configuration for the whole index, because it would need a
  re-index and change every skill's keyword behaviour; the literal leg covers document numbers.
