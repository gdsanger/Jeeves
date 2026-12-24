# ADR 0145: One archive for every document, and it never refuses

- Status: Proposed
- Date: 2026-12-24
- Supersedes: the split into a private and a business archive skill in ADR 0061

## Context

`archive-private` refused what looked like business and `archive-business` refused what looked
private. A VAT assessment addressed to Christian by name fell through both: too much of a
business document for one, no "Perculasoft" on it for the other. Each refusal started a case.
Christian: the difference does not matter to him here, "es muss archiviert werden, Punkt".

He runs a sole proprietorship: private and business documents carry the same name and address,
so the question often has no answer on the paper. And nothing depended on it but one label.

## Decision

- One skill `archive` ("Archivieren") replaces both. It reads kind, issuer, date, amount and
  reference; every field but the kind may stay empty.
- Code archives in any case. An unclear run archives with what is known, at least the file name,
  creates no proposal and starts no case worker. Only a technical failure (model call, timeout)
  or a file gone from the context archives nothing and fails the task visibly.
- The label is `aufbewahren`. `privat` is added when the document clearly is; it is a search
  label the person can change (ADR 0099), decides nothing and is never asked about.
- Titles lose the private wording: "Rechnung · Labor Becker · 03.12.2026".
- The case worker's archive step is applied by the same code (it archived nothing before), only
  to a file the case names.

## Consequences

- Entries archived before keep their titles and labels. Open offers for the old skills become
  one offer for the new one; an old unclear proposal can no longer be run again.
- An instance that lists `archive-private` in `JEEVES_SKILLS_DISABLED` now offers `archive`
  unless it lists that name.
- The archive skill is offered in a mail's "Falsch eingeordnet?" for its attachments.

## Rejected

- Not two skills without checks, because then the person still has to answer a question that
  changes only a label.
