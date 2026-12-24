# ADR 0144: A skill the person picks for a file is carried out, not questioned

- Status: Proposed
- Date: 2026-12-24
- Refines: ADR 0061, ADR 0067, ADR 0101

## Context

Christian uploaded a posting receipt in the dock and picked `archive-private`. The skill decided
that the receipt was "no private document", ended unclear, the case worker started by itself,
used three attempts and handed the question back: archive privately, file for Perculasoft or
ignore? He had already answered it. His words: "der Butler hat zu tun, was ich sage".

Three causes:

1. Every upload skill first checks whether the file is its case. That is right when Jeeves
   chooses, and wrong when the person did. The run did not know the difference.
2. The upload form started the skill without the archive follow-up. Even an `ok` result of an
   archive skill picked there archived nothing, and the task still counted as done.
3. An unclear run about a file starts the case worker, which looks for another way.

## Decision

- `Task.chosen` records that the person picked this skill for this file: a skill in the upload
  form, a clicked upload suggestion, "Stattdessen", an attachment's skill in "Falsch
  eingeordnet?". "Neu analysieren" keeps it. Only code that handles such a click sets it; never
  a model, an agent, an event or an MCP call.
- `run_skill(chosen=True)` appends one section to the system prompt: do not judge whether the
  file fits, follow the person's own words, leave out what the file does not show, never invent
  a value. Unclear is left for a value the result cannot do without. It holds for every skill,
  local ones included; the repository's upload skills make their check conditional as well, so
  the prompt does not contradict itself.
- An unclear run of a chosen skill goes to the person. The case worker does not start by itself;
  "Bis zur Lösung bearbeiten" stays.
- `service.submit` sets the archive follow-up, so no way to start an archive skill can miss it.
- A skill picked at the upload runs beside the index job and the reading of a scan. The archive
  therefore indexes the upload if nobody has yet, and text indexed later keeps the archive's
  title, labels and fields.

## Consequences

- Category, targets, approval and the tool gate are unchanged: a chosen KiGis skill still ends
  as a proposal, and KiGis still refuses what is no invoice.
- A wrong pick is carried out. An archived file can be relabelled or removed on its source page.
- Whether the file fits is still decided by a prompt, not by code; a model may in rare cases
  answer unclear all the same.

## Rejected

- Not dropping the checks from the skills, because the mail butler and the case worker choose
  skills themselves and need them.
- Not an input field for the skill, because inputs can come from an agent's model.
