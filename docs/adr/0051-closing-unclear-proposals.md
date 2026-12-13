# ADR 0051: Closing unclear proposals, one entry per agent case

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0025

## Context

A mail-butler run on a Tuya platform announcement ended unclear. Christian found two entries
under "Braucht dich" for the same mail (the agent's proposal and the one of its `trash-mail`
step, both unclear), a title cut mid-word ("… vorges") and only one way out, a grey
"Erledigt" button that did not read as one. The case felt stuck.

## Decision

- An unclear proposal has no actions, so there is nothing to approve or reject. It offers two
  closings, both a person's click in the app:
  - **Erledigt** (`dismissed`): the person took care of it.
  - **Verwerfen: nichts zu tun** (`rejected`, `approvals.discard`): there was nothing to do.
    For a Sentry proposal this also quiets the notice (ADR 0041), as before.
  `discard` refuses a pending proposal; that one is rejected ("Ablehnen").
- When an agent ends not ok, its proposal carries the case to the person. Unclear proposals of
  its own steps are closed as `folded` ("Zusammengeführt", `approvals.fold`, audited, no
  person) and listed on the agent's proposal. Only unclear ones: a pending step proposal has
  actions and stays a choice of its own.
- Proposal titles are shortened by code (`approvals.short_title`, 160 characters): the first
  sentence if it is long enough, else cut at a word with "…". The full text stays the summary.

## Consequences

- One mail, one entry under "Braucht dich" in the common case.
- Proposals that already exist are not folded; they are closed one by one.
- The autonomy degree counts a folded proposal like an unclear one.
