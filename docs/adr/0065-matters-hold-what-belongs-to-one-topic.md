# ADR 0065: Matters hold what belongs to one topic

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0027, ADR 0028, ADR 0042, ADR 0056

## Context

Everything about one topic is in Jeeves, but each thing stands on its own: an exchange with a
client about settlements (several mails, a few files, a todo, a KiGis document) is five sources
that know nothing of each other. Christian thinks in topics ("Verrechnung Gotschall"), and a
skill that answers one mail without the earlier ones or the agreed amount answers half the
question.

## Decision

- **A matter ("Vorgang") is a relation in the context**, not a copy: `Matter` (title, status
  open / waiting / done, context labels, Christian's notes) and `MatterItem` (one URN per item,
  unique per matter) live in `jeeves.context`. Items are sources Jeeves holds (mail, upload,
  todo, Outline document) or a reference to another application (any URN such as
  `kigis:beleg:R-2026-0042`, with a title and an optional https link typed by the person).
  Reading goes through `jeeves.context.matters`; writing only through
  `jeeves.orchestration.matters`, and only the person changes title, status, labels and notes.
- **Item states keep decisions:** `attached`, `suggested`, `dismissed`. Removing an item or
  dismissing a suggestion sets `dismissed`; no rule attaches or suggests it again, only the
  person can attach it on purpose.
- **Mails follow by code, without a model:**
  - Attaching a mail also attaches the other mails Jeeves has of the same thread
    (`conversation_id`) and suggests the latest `JEEVES_MATTER_SENDER_SUGGESTIONS` earlier mails
    from the same sender.
  - A new mail (`ingest_mail`) is **attached** to every open matter that holds a mail of its
    thread and **suggested** to every open matter that holds a mail from its sender.
  - A thread is unambiguous, a sender is not (one person writes about several topics), so the
    sender rule only suggests. Mails from Christian's own mailboxes never match by sender.
  - Suggestions are shown on the matter and on the mail's source page and decided by a click.
- **Skills on a matter come from declarations:** `suggest_for: [matter]` (new value) offers a
  skill on the matter page. The linter requires the input `matter_urn` and allows no other
  required inputs than `matter_urn`, `mail_urn` and `options`, because code builds exactly those:
  the matter, a mail of the matter the person picks (default the newest; a mail outside the
  matter is refused) and the options a recommendation may choose from. One run per skill and
  matter at a time.
- **The matter reaches a skill in its own `<matter>` section** (`jeeves.skills.runner`): title,
  status, labels, notes, then every item in an `<item>` block, oldest first, with date, sender
  and its text from the index (a mail with its attachments), shortened per item
  (`JEEVES_MATTER_ITEM_MAX_CHARS`) and in total (`JEEVES_MATTER_PROMPT_MAX_CHARS`). A removed
  source gives no text; an item that already has its own section is listed without text. All of
  it is data. The notes are the most recent word and win over an item.
- **Results stay at the matter:** skill tasks carry the matter as `origin_urn`; the page shows
  their results in the timeline, the newest summary as "Stand" with how many items came after
  it. Nothing re-runs by itself (costs).
- **Shipped skills**, all category C: `matter-summary` (Stand and open points, writes nothing),
  `matter-advice` (up to three options from the code list: summarise, reply, todo, waiting,
  close, nothing; writes nothing) and `matter-reply-draft` (reply to one mail of the matter with
  all of it as background; Outlook draft through `draft_reply` after approval, target from the
  mail, never from the model).
- **Search within a matter** covers its items and their mails' attachments (`urns` filter of
  `jeeves.context.service.search`). The matter page also searches the whole context and attaches
  ticked hits in one step.
- **MCP:** `list_matters`, `get_matter`, `create_matter`, `add_to_matter` and `search_context`
  with `matter_id`. They change only Jeeves; skills on a matter still start in the app or with
  `start_task`.

## Alternatives not chosen

- Not labels on sources as matters, because a label has no title, status, notes or history, and
  a label filter cannot hold a reference to KiGis or Agira.
- Not a skill that groups sources, because grouping is state the person owns; a model may not
  decide what belongs together, code rules and clicks do.
- Not attaching mails by sender automatically, because one sender writes about several topics;
  a wrong attachment would silently enter every later summary and reply.
- Not the existing `Suggestion` model for matter skills, because those are offers ranked once per
  upload or todo; a matter offers its skills permanently and needs no ranking.
- Not "case" as the name, because "Fall" is already taken by support cases (ADR 0057) and the
  autonomy count (ADR 0045).
- Not copying item texts into the matter, because the index is the one place for text; a copy
  would go stale and survive a removal from the context.
