# ADR 0030: Memory: confirmed facts and experience from the audit log

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0022; memory concept in the Outline document "Jeeves-Keller: Struktur"

## Context

The memory concept knows working memory, facts and preferences, and experience. Durable facts
must only be used after Christian confirms them. Memory may shape judgement and tone, but must
never decide approvals or targets.

## Decision

- `Fact`: text (max 300 characters when proposed), context labels, status proposed / confirmed /
  rejected / retired, origin user or skill. A fact typed in the app is confirmed at once.
- A skill may return up to three suggestions in the optional envelope field `remember`. Code
  stores them as proposals (duplicates skipped); they are used only after confirmation on the
  page "Gedächtnis". Confirm, reject and retire happen only in the app and are audited.
- `Experience` per skill: condensed by code from the audit log of the last
  `JEEVES_EXPERIENCE_WINDOW_DAYS` (90): runs by outcome, proposals approved, approved by rule,
  rejected, expired, and the arguments corrected most often. No model call; the same log gives
  the same text. Job `jeeves:experience` hourly. Proposal expiry is now audited per proposal.
- Skills get memory in its own `<memory>` section before the input: confirmed facts without
  labels or sharing a label with the run, plus the skill's experience. The envelope
  instructions say it never names recipients, objects or projects.
- `jeeves.rules` and `jeeves.approvals` never import `jeeves.memory` (contract test, and the
  import-linter layer keeps siblings independent). Admin views of memory are read-only.
- Working memory (per conversation) follows with the chat.

## Consequences

- Skills learn from how their proposals were received without fine-tuning or extra cost.
- Wrong facts cannot slip in unseen: every fact passed a person once and can be retired.
