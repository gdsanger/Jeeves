# ADR 0008: Language: English code, German UI

- Status: Accepted
- Date: 2026-12-12

## Context

The repository is public; the user interface is used by a German speaker.

## Decision

Code, identifiers, commits and repository docs in English. All UI strings are marked for gettext from the start; only German is shipped, without translation maintenance.

## Consequences

Adding another language later is possible without touching templates.
