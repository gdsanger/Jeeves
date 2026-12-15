# ADR 0088: A web research can be given background from Christian's world

- Status: Proposed
- Date: 2026-12-15
- Refines: ADR 0087

## Context

The first real research (Claude release notes) reported on the TypeScript SDK although Jeeves
uses the Python Agent SDK, and its "what this means for Jeeves" parts were only generic
hints: the agent knew nothing about Jeeves.

## Decision

- A research may carry **background**: a free text (≤ 4,000 characters), one of the person's
  matters and up to five sources from the context. The person picks them in the start form; a
  matter page and a source page offer "Im Internet recherchieren" with the background
  prefilled. Code checks that the matter is the person's and each source is in the context
  (not removed). They are task inputs, like the other settings.
- The new context source `research_background` (`jeeves.skills.web_sources`) builds a
  `<background>` section, the matter's usual `<matter>` section and one
  `<background_source>` section per source (text from `jeeves.context`, shortened), all as data.
- **Background and raw web pages never share a prompt.** Only the report skill reads
  `research_background`; the linter refuses a skill that declares it together with `web`. A
  page therefore cannot ask the model to put Christian's material into a search query.
- The agent planner sees the background text (it is a task input) so it can aim the queries at
  the right product and version; its instructions say to search for the public topic and never
  put personal details into a query. Matter and sources reach it only as URNs.
- The report gets a section "Bedeutung für dich" when there is background; exports, archive and
  issue contain the report, not the background itself.

## Consequences

- Rejected: giving the background to the round skill. Better queries would not be worth a prompt
  where an attacker's page and Christian's documents meet.
- Rejected: automatic background (memory, search over the whole context). The person chooses
  what a research may know, as with every other source of a skill.
