# ADR 0076: New mails are suggested to matters by topic

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0065, ADR 0064, ADR 0072

## Context

Matters (ADR 0065) follow a mail by code: a new mail of a thread a matter already holds is
attached, a new mail from a sender a matter holds is suggested. Two gaps remain. A mail about the
same topic from someone else, or in a new thread, finds its matter only if Christian attaches it
by hand. And the suggestions are only shown on the matter page and on the mail's source page,
so a suggestion waits until Christian happens to open one of them.

## Decision

- **Topic is measured by code, never judged by a model.** A scheduled job
  (`jeeves:matter-topics`, every 10 minutes, `jeeves.orchestration.matters.check_topics`) compares
  each newly arrived mail with the open matters. It embeds the subject and the start of the body
  (the header lines Von, An, Datum are left out: they are alike in every mail) and takes, per
  matter, the cosine similarity of the closest chunk among its items and their attachments
  (`jeeves.context.service.similarity_to`).
- **Similar is not the same, so a topic only suggests.** The matters at or above
  `JEEVES_MATTER_TOPIC_MIN_SIMILARITY` (default 0.7), at most `JEEVES_MATTER_TOPIC_SUGGESTIONS`
  (default 2), closest first, get the mail as a suggestion (`via = topic`) with the measured
  similarity stored on the item and shown as the relevance the search shows (ADR 0064).
- **Which mails are compared:** each mail once (`MailMessage.topic_checked_at`, set also when
  nothing matched), only within `JEEVES_MATTER_TOPIC_DAYS` (default 3) of its arrival, so the
  first run after the deploy suggests no old mail, and only after
  `JEEVES_MATTER_TOPIC_DELAY_MINUTES` (default 15), so the triage can hide advertising, spam and
  routine notices first; a hidden or removed source is never compared (ADR 0072). A mail its
  thread already attached to a matter is left to the thread rule.
- **Decisions stay decisions:** the topic rule, like thread and sender, never touches an item that
  exists on a matter in any state; a dismissed suggestion never comes back.
- **Host down, nothing lost:** if the embedding host does not answer, the job stops and leaves the
  mail unchecked; the next run continues. Time budget plus the embedding HTTP timeout stay below
  the cluster timeout (contract test).
- **The dashboard shows what is new on matters** (card "Vorgänge", `matters.board`): open
  suggestions of every rule (sender, topic) with "Zuordnen" and "Gehört nicht dazu" in one click,
  and the mails attached by their thread in the last `JEEVES_MATTER_BOARD_DAYS` days. Hidden
  sources and closed matters are left out. It never counts towards "Braucht dich".

## Alternatives not chosen

- Not attaching by topic automatically, because one wrong attachment silently enters every later
  summary and reply of the matter (the same reason the sender rule only suggests).
- Not a model that decides which matter fits, because grouping is state the person owns; code
  measures, the person decides (ADR 0065).
- Not comparing the whole indexed mail text, because its header lines are the same in every mail
  and would make any two mails look alike.
- Not running the comparison during the mail intake, because the intake does not embed (it stays
  short, ADR 0034) and the triage has not hidden noise yet.
- Not a count in "Braucht dich", because a suggestion is an offer, not something waiting on
  Christian.
