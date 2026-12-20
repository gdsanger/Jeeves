# ADR 0129 · Check a capability in a case or matter

- Status: Proposed
- Refines: ADR 0128

A failed attempt can point to an existing capability with missing setup, an unclear case, or a
product gap. A person can request a capability check from an owned case, support case or matter.
The background task examines a bounded excerpt from that record and an optional note describing
where the person got stuck. The request uses the AI gateway and the existing task queue and budget.

The model compares the evidence with the catalogue and can suggest a matching capability, a possible
gap or an unclear result. For a match or gap, code requires a verbatim evidence excerpt. Code also
resolves any capability ID against the actual catalogue and determines whether the declared
prerequisites are present. A gap stays a suggestion. The source and latest check remain traceable
from the result page. Neither a ticket nor a user preference is created by the check.

Only one check per source can be queued or running at a time. Interrupted checks are visible and
can be started again by the person. The task result contains a short excerpt and explanation. Audit
events retain their existing metadata-only shape. Absent IDs alone carry no conclusion about gaps.
