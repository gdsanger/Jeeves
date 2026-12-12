# ADR 0009: Skills: Agent Skills format plus Jeeves metadata, built by AI

- Status: Accepted
- Date: 2026-12-12

## Context

Skill definitions in comparable platforms become complex and hard to oversee quickly.

## Decision

A skill is a folder with `SKILL.md` (open Agent Skills format) plus `jeeves.yaml` (category A/B/C, provider and model, input/output schema, declared actions, cost limit, required connections). Skills are created and changed by AI through the Jeeves MCP server; a linter validates them everywhere. There is no dedicated skill editor UI, at most a raw view of the file content.

## Consequences

The same skill runs in Jeeves and in Claude Desktop / Claude Code. The MCP server needs tools to create, lint and test skills.
