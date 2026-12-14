# ADR 0084: Files are uploaded on a matter; a matter names its Agira project

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0065, ADR 0024, ADR 0052

## Context

A file that belongs to a matter had to take a detour: upload it on the dashboard, wait for
Jeeves to offer skills, open the source, then attach it to the matter. Christian wants to drop
files right on the matter, into the context and onto the matter in one step. He also wants to
say which Agira project a matter is about.

## Decision

- **Upload on the matter** (`jeeves.orchestration.matters.add_files`, card "Dateien hochladen",
  up to 10 files at once): each file goes the usual way of an upload, `storage.store`, the index
  job (text, vision for scans) and the `upload.received` event, and is attached to the matter
  by the person. Nothing else is new about it, so nothing in the context depends on where it was
  uploaded.
- **No skill offer for these files.** The dashboard upload offers fitting skills because Jeeves
  does not know what the file is for (ADR 0067). On the matter the person already said where it
  belongs, and the matter's own skills read it; an offer would cost a model call for nothing.
  The source page keeps all its actions for such a file.
- **A file Jeeves already holds** (same checksum) is only attached: no second event, its text is
  indexed again like on the dashboard. A file the person once removed from the context is
  attached but stays removed (ADR 0056); the page says so and points to the source page to
  restore it. Uploading is not a restore.
- **One bad file does not stop the others:** an empty or too large file is refused by storage and
  named; the rest are stored.
- **Agira project on the matter** (`Matter.agira_project` plus the name as picked): the person
  picks it from Agira's project list, read through the *read* tool `list_projects` of the
  connection `agira` (`jeeves.skills.sources.agira_project_list`). The pick is checked against
  that list before it is saved; a number that is not in it is refused. The list is loaded only
  when the person opens the picker: the matter page itself never calls Agira.
- **The project is context, not a target.** Skills on the matter read it in the `<matter>`
  section (`agira_project="#25 Jeeves"`) and `get_matter` returns it over MCP. Where an issue is
  created is still decided by the rules (ADR 0023); handing the matter's project to an issue
  skill as a target would be a later, separate decision.

## Consequences

- Migration `jeeves_context 0008` adds `agira_project` and `agira_project_name` to `Matter`.
- If Agira is unreachable or `list_projects` is not classified *read*, the picker says so and
  nothing changes.
- Rejected: storing the project as a reference item (`agira:project:<id>`) on the matter. It would
  show up in the timeline like a document and could be attached several times; a matter is about
  at most one project.
