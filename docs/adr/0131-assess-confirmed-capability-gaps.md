# ADR 0131 · Assess confirmed capability gaps

- Status: Proposed
- Refines: ADR 0130

A group of confirmed observations should show what is known, where an estimate is useful, and
where more information is needed. The gap detail presents three dimensions separately.

| Dimension | Source | Interpretation |
| --- | --- | --- |
| Frequency | Database count of distinct source records | All sources plus those first confirmed in the last 90 days. Repeated checks of one source do not increase the count. |
| Impact | AI estimate from up to eight recent distinct sources | Low for convenience, medium for meaningful manual work or delay, high for a serious consequence supported by a cited observation. Unknown when evidence is insufficient. |
| Effort | AI estimate from the observed need and the capability catalogue | Small for a focused change, medium for a workflow using existing building blocks, large for a major change such as a new integration or data model. Unknown when scope or the connection to existing capabilities is unclear. |

A person starts the optional estimate from a gap. It is an ordinary queued task behind the AI
gateway and budget. It receives short stored excerpts and catalogue metadata rather than loading
source documents or looking up external data. The assessment stores short German reasons and
references. Code checks the references and falls back to unknown if they do not support a rating.
The page marks an assessment stale when observations have changed, including after a merge. The
frequency figures are always read from current records and do not depend on AI availability.

The three dimensions support prioritization without inventing time savings, days of work or a
combined score. User decisions and development proposals are later roadmap work.
