# ADR 0024: First app screens: inbox, studio raw view, upload with instruction

- Status: Accepted
- Date: 2026-12-12
- Refines: ADR 0015, ADR 0014

## Context

K2 needs a place where a person decides proposals, sees skills and rules, and hands files to Jeeves. The full dashboard follows in K3.

## Decision

- Server-rendered Django templates in the approved dark/brass style, HTMX vendored as a static file (no CDN, no build step). Login with Django auth.
- Inbox: open and recently decided proposals; detail with actions, target arguments, correction (JSON per action) and approve/reject. The approve form carries the fingerprint the person saw.
- Studio: raw, read-only view of `SKILL.md` and `jeeves.yaml` with linter findings, rules and the tool catalogue. Changes go through the AI (skills) or the admin (rules, tool classification) for now.
- Upload: files go through `jeeves.storage.service.store`, content-addressed by SHA-256 (stored once, original name only in the database), max 25 MB, delivered only through an authenticated download view with `nosniff`. With a skill selected, the skill runs in django-q with inputs `instruction`, `upload_urn`, `filename`, `content_type`.

## Consequences

The file content itself does not reach the model yet; text extraction belongs to the context work (K4). Until then a skill sees the instruction and the file's metadata.
