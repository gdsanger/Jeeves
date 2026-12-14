# ADR 0072: Advertising, spam and routine notices stay out of the context

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0028, ADR 0034, ADR 0056, ADR 0069

## Context

Every mail is indexed the moment it arrives (ADR 0034), before anyone knows what it is. The
source list and the search therefore filled with advertising ("Letzte Chance zum Einkauf von
Geschenken", "Merry Christmas from Verne"), spam ("Kennst Du Helga Klein?") and routine
notices of platforms ("Bitcoin Block #207 Mined on EasyMining!", "A boost token is about to
expire"). They carry nothing anyone wants to find again, cost embeddings and push real hits
down. The memory already refuses facts about newsletters (ADR 0050); the context did not.

The decision what a mail is belongs to the triage, which runs after the intake. Its text has to
stay readable for the butler's later steps (`mark-mail`, `trash-mail`) and for "Falsch
eingeordnet?" (ADR 0060), which read the mail through the context by URN.

## Decision

- **Code hides, the triage only sorts.** After every step of an agent, code
  (`jeeves.orchestration.noise.sweep`) reads the latest successful triage of the task's mail.
  It hides the mail from the context if the triage sorted it as `newsletter` (advertising only,
  ADR 0069) or `spam`, or as `info` with `routine: true`.
- **`routine` is a new field of the triage**, true only for routine automatic notices without
  lasting value (mining blocks and payouts, boost or bonus tokens, a platform's new filter, a
  generic seasonal greeting). It is false for security advisories, monitoring and firewall
  alerts, account, contract, tax and compliance notices, confirmations, notifications from
  people and Christian's own applications, and whenever the triage is unsure.
- **When in doubt, the mail stays:** an unclear triage, an older triage without the field, any
  other kind. Mails stay under "Info" either way; that list reads the triage, not the context.
- **Hidden is a status of the source** (`excluded`, with `excluded_as` = newsletter, spam or
  routine). Its embeddings are dropped and never made again (`reindex_pending` skips it, a new
  `index_text` keeps it hidden and unembedded). No search returns it: not the search page, not
  MCP `search_context`, not `context_sources`, not the search inside a matter. Its text stays
  readable by URN (`text_for`, `full_text`, MCP `read_source`), because Jeeves' own work on the
  mail goes on.
- **The mailbox is never touched.** Binning stays the job of `trash-mail`, with its approval.
  Attachments are not hidden: a stored file is shared by every mail that carried it.
- **A person's word wins for good.** The source page of a hidden mail says why and offers
  "Doch im Kontext behalten" (`context.keep`): the mail is searchable again after the next
  reindex, and code never hides it again (`kept_at`). Choosing another skill under "Falsch
  eingeordnet?" keeps the mail as well. The search page lists hidden sources on request
  ("Ausgeblendete zeigen"). "Aus dem Kontext entfernen" (ADR 0056) works on them as before.
- **The backlog** is hidden by `manage.py exclude_noise`, which runs with every deploy over all
  triage runs; a mail a person kept or reclassified is left alone. Older triage runs carry no
  `routine`, so routine notices from before stay until a person removes them or the mail is
  analysed again.
- Hiding and keeping are audited (`context.source_excluded`, `context.source_kept`), with
  metadata only.

## Alternatives

- Not indexing at all until the triage has run: not chosen. The triage reads the mail from the
  context, and mail would be missing from search for as long as the butler waits.
- Deciding by headers (`List-Unsubscribe`, `Precedence: bulk`) at intake: not chosen. Security
  advisories, Sentry, GitHub and LinkedIn carry the same headers; it would hide exactly the
  cases that should stay.
- A tombstone as for "Aus dem Kontext entfernen": not chosen. It deletes the text, so
  `trash-mail` and "Falsch eingeordnet?" would read an empty mail.
- A rule per sender (EasyMining, Verne): not chosen. A list to keep by hand; the triage already
  sees every mail.
- A new triage kind for routine notices: not chosen. They are information and still belong
  under "Info"; only their place in the context changes.
