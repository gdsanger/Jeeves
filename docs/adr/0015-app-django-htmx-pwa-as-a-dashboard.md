# ADR 0015: App: Django + HTMX PWA as a dashboard

- Status: Accepted (chat provisional)
- Date: 2026-12-12

## Context

Christian wants a dashboard with integrated chat and AI-first file handling.

## Decision

The app is a Django + HTMX PWA without offline mode, a client of the core services only. Start screen is a dashboard (own butler style). Chat is integral; files can be uploaded with an instruction, or without, in which case Jeeves proposes three options in the assistant bar. Whether the chat stays like this is deliberately left open.

## Consequences

Static mockup first; build only after it is approved.
