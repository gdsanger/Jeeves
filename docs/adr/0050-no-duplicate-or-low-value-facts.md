# ADR 0050: No duplicate or low-value facts in memory

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0030

## Context

After the first day of mail runs, the page "Gedächtnis" held near-duplicates ("Kalle = Karl
Ebner …" twice, the Findus dev server twice, Lieferando twice) and facts of no use ("Christian
erhält Newsletter von X an …"). The skip in ADR 0030 only caught identical text. Every
duplicate costs Christian a click to confirm and later one to clean up, and dilutes the
`<memory>` section of every prompt.

## Decision

- Before a proposal is stored, `jeeves.memory` compares it with all proposed, confirmed and
  rejected facts. Two facts are alike if the cosine similarity of their BGE-M3 embeddings is at
  least `JEEVES_MEMORY_SIMILAR_COSINE` (0.88), or if at least `JEEVES_MEMORY_SIMILAR_WORDS`
  (80 %) of the shorter fact's significant words are in the other one (at least three shared
  words; prefixes of four or more letters count). Words are the fallback when the embedding
  host is down or a fact has no vector yet. Retired facts are not compared: they no longer
  hold, so the fact may come back.
- What happens with a match is decided by code, keeping the richer version (more significant
  words):
  - like a rejected fact: skipped, even if richer. Christian said no.
  - not richer than the match: skipped.
  - richer than a pending proposal: replaces the proposal's text (`memory.fact_merged`).
  - richer than a confirmed fact: a new proposal that names the confirmed fact
    (`Fact.supersedes`). Confirming it retires the older fact in the same transaction, audited
    as `memory.fact_retired` with `superseded_by`. Rejecting it leaves the older fact as it is.
- Facts about newsletters, advertising, marketing, coupons and spam are refused by code
  (`memory.fact_skipped`, reason `low_value`); the envelope instructions also tell skills not to
  propose them nor anything already in `<memory>`. Every skip is audited with metadata only.
- Fact embeddings are only used for this comparison; they never reach a prompt. A proposal is
  embedded when it is made (one gateway call per run with suggestions); facts without a vector
  are embedded by the hourly `jeeves:experience` job, one batch per run inside the short
  cluster timeout.
- The memory page marks facts that look alike ("Ähnlich wie: …") and a replacing proposal
  ("Ersetzt nach Bestätigung: …"), from stored vectors and words only; a page view never calls a
  model. Existing duplicates are cleaned by Christian with "Nicht mehr gültig". No fact is
  deleted, and a confirmed fact changes only by his click.

## Consequences

- Fewer, richer facts to confirm; the prompt section stays short.
- A wrong match costs at most a skipped suggestion (audited, and the skill may propose it again
  in other words); it never changes what Christian confirmed.
- The thresholds are settings. If the words fallback proves too eager or too lax, they are
  tuned there, not in a prompt.
