# ADR 0130 · Collect confirmed capability observations

- Status: Proposed
- Refines: ADR 0129

A possible gap from one check is a useful observation. A group of observations makes the
underlying need easier to investigate across cases. J21 stores that group only when the person
confirms the result of a completed J20 check with a recorded excerpt.

From the check page, either give the group a title or select an existing group. Within the same
owner's collection, identical titles after Unicode normalization, case folding and whitespace
normalization go to the same group. The person can merge groups with different titles. A merge
retains every confirmed check and treats old titles and links as aliases for the destination.
The operations are serialized per owner and a check can be confirmed only once.

Each observation references its original task, which holds the already stored excerpt and
source reference. Lists count distinct source records, so running another check on the same
case preserves the evidence without increasing the number of sources. The list and the detail
page are private to the owner. Audit entries record confirmation and grouping by ID.

The collection records evidence for later assessment. Prioritization, broader detection,
automatic similarity matching and creating implementation tickets are separate roadmap work.
