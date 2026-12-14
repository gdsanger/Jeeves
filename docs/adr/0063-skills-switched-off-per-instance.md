# ADR 0063: Skills can be switched off per instance

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0009, ADR 0033

## Context

Jeeves gets a second, independent instance (an employer's server) built from the same
repository. Skills are files in the repository (ADR 0009), so every instance gets all of them
with the image; skills accepted from drafts (ADR 0033) live in that instance's
`JEEVES_LOCAL_SKILLS_DIR` and stay there. Some repository skills only make sense in the private
instance: they hand over to KiGis or MoneyPlan, or archive private uploads. In another instance
they would still be offered after an upload, on "Falsch eingeordnet?" and to the mail butler,
and their actions could only fail after approval because the connection is missing.

## Decision

- **`JEEVES_SKILLS_DISABLED`** (environment, comma-separated skill names) switches skills off
  for one instance. `jeeves.skills.definition.load` refuses a disabled skill, so it is never
  offered (uploads, todos, mails, quick actions, upload bar), never run and never listed to an
  agent; an agent step that names one ends as `skill_not_allowed`.
- **The linter ignores the switch.** CI checks the repository, not an instance; an agent that
  lists a disabled skill stays valid and simply works without it.
- The studio and the MCP tool `list_skills` show a disabled skill as such, with its files.
- Instance-specific skills go through drafts into that instance's `JEEVES_LOCAL_SKILLS_DIR`,
  never into the repository. Nothing is exported or imported between instances.

## Alternatives not chosen

- Not an export/import command, because repository skills already arrive with the image, and
  copying a database or local skills between instances would carry exactly what must stay
  behind (facts, rules, connections).
- Not hiding skills whose connection is missing, because a connection's presence is no
  decision: an instance may simply not be set up yet, and skills without actions (archiving)
  would never be caught.
- Not a switch in the database or app, because it is a property of the deployment, set once
  with the other environment, and a model or MCP client must not be able to change it.
