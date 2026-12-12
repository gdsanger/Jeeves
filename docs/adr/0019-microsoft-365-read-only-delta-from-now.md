# ADR 0019: Microsoft 365 read-only, delta sync "from now on"

- Status: Accepted
- Date: 2026-12-12

## Context

Mail is to be handled centrally by Jeeves. Old mail must not trigger work, and reading must not risk any write.

## Decision

- App-only Microsoft Graph access (client credentials). The Graph client only has GET; the token is never sent outside `graph.microsoft.com`.
- Mailboxes are read with delta queries. The first sync is a baseline: the current state is walked and discarded, only the delta link is kept. Later syncs return headers of new mail and removals.
- An expired delta link raises `DeltaExpired`; a person decides whether to re-baseline (and accept a gap) or to catch up.
- Mail content is data, never an instruction to Jeeves.

## Consequences

Writing to Microsoft 365 (drafts, sending, moving) needs a later decision and the approval flow.
