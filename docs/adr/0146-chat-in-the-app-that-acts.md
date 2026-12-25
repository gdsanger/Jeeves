# ADR 0146: A chat in the app that acts, with approval tiles

- Status: Proposed
- Date: 2026-12-25
- Issue: #197
- Supersedes: "no general chat in the app" in ADR 0056 and ADR 0078, and the open chat of
  ADR 0015 (F02)
- Refines: ADR 0025 (step loop), ADR 0033 (MCP server), ADR 0042 (todos), ADR 0074 (chat mail)

## Context

F02 was decided only provisionally: a slim assistant bar, no second chat ecosystem, long
conversations in Claude Desktop through the Jeeves MCP server. Since then Jeeves has todos,
matters, skills, agents and approvals of its own. Christian wants to tell Jeeves in the app what
to do ("Leg mir eine Aufgabe für xyz an"), have it done, and approve what goes outwards in the
same place. Telegram should be able to use the same service later.

## Decision

### Role and conversations

- The PWA gets a chat page that acts. It is for giving orders, asking back and asking about the
  context. It does not replace Claude Desktop for long research or writing.
- There are several short conversations: a button starts a new one, recent ones are listed. Only
  a bounded window of the current conversation reaches the model.
- The history is working memory, not knowledge: it is never indexed, never searched by skills,
  and no fact is kept without the person's confirmation (ADR 0050). A conversation is deleted
  90 days after its last message; tasks, proposals and audit entries stay.
- The person can delete conversations earlier: ticked in the list, then one click. The same
  things stay; changes still waiting for a click go with it, unexecuted. A conversation Jeeves
  still works in (a reply, a new version of a proposal) is kept. There is no archive: the history
  is working memory, and what matters lives on as a todo, matter or proposal.

### Runtime and service

- The chat is a service independent of any surface (`jeeves.orchestration.chat`; the loop lives
  in `jeeves.agents`). The web views only call it.
- It uses Jeeves' own step loop (ADR 0025): one structured decision per step, one model call per
  job, through the gateway. No native tool use, no Agent SDK, no streaming. The page polls while
  a message is being worked on.
- Each message has a limit of steps and of cost. Budget, price, strict mode and audit apply as
  for any model call. Audit entries and logs hold no message text.
- The tool list is fixed in code. Model and limits are settings (`JEEVES_CHAT_*`); an empty
  model switches the chat off.

### What it may do

- Read: search, sources, todos, matters, the state of tasks and proposals.
- Directly, without approval: capture a todo, change it, set its follow-up day, mark it done,
  create a matter and add items to it. Code shows each change under the reply, with a link. A
  description is only added to, never replaced.
- Skills start as ordinary tasks, on an item of the conversation (mail, file, matter, open todo):
  exactly those declared for it (`suggest_for`), plus analysing a mail again with the mail butler,
  the only agent. Code builds the inputs. The hint is what the person typed (the last messages),
  never the model's wording, because the conversation may hold foreign text. Their proposals
  follow the rules, so category A runs by rule and everything else waits for approval.
  `Task.chosen` is never set by the chat.
- Handing a todo to a skill takes it off the open list, so in a marked conversation it needs a
  click like any change of a todo.
- A mail goes only through `jeeves.orchestration.outgoing_mail` (category C, ADR 0074).
- The case worker is not a chat tool; it stays a click (ADR 0101, ADR 0104).
- No web access in the first version: private data and raw pages do not share a prompt.

### Foreign text

A mail, a file or a page of another system can contain instructions. So code marks the
conversation as **foreign** when the chat read text the person did not write: context sources,
matters, support cases, researches, proposals and every todo the person did not type themselves,
text shared from another app included (`Todo.own_words`; unknown origin, so every todo from before step 2, counts as foreign). The mark
stays, because a later reply can repeat what was read. A new conversation starts unmarked.

In a marked conversation changing a todo, setting a follow-up day and marking it done are not
executed: they appear as a tile and need a click. The tile is bound to the todo's title, status
and the fields it replaces; if one of them changed since, the click does nothing. Capturing and creating stay direct, limited by the
steps per message; a todo captured there does not count as the person's own words.

Of a todo the person typed, the model gets those words, not the title or description that a skill
wrote after reading the context. Looking up one todo by its words or number returns only that
one, so the conversation usually stays unmarked.

### Targets

The model never sets a target on its own say-so. Code accepts a recipient, project or object id
only if

- it stands literally in a message the person typed, or
- it is a record that code returned in this conversation, or comes from a rule,

and checks this itself. Otherwise the chat offers the candidates code knows as buttons, or asks.
A todo or matter to be changed must likewise be one code returned in this conversation. An
address found only in foreign text is offered as a button, never taken. The button sends the
address as the person's own message.

For a mail this means: the recipient is typed by the person or one of their contacts that
`find_address` returned (people and organizations, ADR 0125); people they only exchanged mail with
are offered as buttons and not shown to the model. The mailbox is the mail's own, one the person
named (address or context label) or the one of a matter's labels; else the mailboxes are offered.

### Approval tiles

- A proposal made from the chat appears as a tile with "Freigeben" and "Ändern". Only the click
  approves, through `jeeves.approvals` with the proposal's fingerprint. No text does, and the
  chat has no approval tool. The proposal stays in the inbox as usual; both show one state.
- The tile holds the same correction fields as the proposal page (a mail body in its editor,
  ADR 0073). The person can also ask for a new version in words: it replaces the old
  proposal, which closes only once the new one exists (`approvals.supersede`, status folded) and is not
  counted as a rejection. An unclear new version replaces nothing.

### Files

- A message can carry up to ten files, also without text. They go the usual upload way
  (`jeeves.orchestration.chat_files`): stored content-addressed, indexed, one `upload.received`
  event for a new file. No skill is offered in the dock, because the message says what to do.
- One refused file (too large, empty, removed from the context by the person) refuses the whole
  message; otherwise the reply would work on half of what was meant.
- The file is a known item of the conversation: the chat can read it, start a skill declared for
  uploads on it or add it to a matter. Name and text are data, so the conversation is marked as
  foreign as soon as a file is sent.
- The reply waits until the file is read, for a photo or scan until vision is done. Waiting holds
  no worker: the end of the reading job wakes the reply, once. While the emergency stop holds the
  reading, the reply goes on and says that the text is missing; a lost job is given up by
  recovery in the same way.
- A file is never attached to a mail by the chat; the person does that on the tile (ADR 0098).
- Deleting a conversation leaves its files in Jeeves, like every upload.

### Telegram later

Telegram may use the same service. It never approves: a tile there is a link into the app. The
rule "approving happens only in the app" is unchanged.

## Delivery

1. Chat service, conversations, step loop, read tools, chat page.
2. Todos and matters directly, the foreign mark, the confirm tile.
3. Skills, agents and mail with approval tiles and the target check.
4. File upload in the chat (directly after the first version, the usual upload way).
5. Telegram (its own issue).

## Alternatives

- Not a command line without history, because follow-ups ("do the same for tomorrow") are the
  point of a chat.
- Not a full chat replacing Claude Desktop, because that is a second chat ecosystem (F02) with
  far more cost.
- Not native tool use in the gateway or the Agent SDK for now: the existing loop keeps budget,
  timeouts and audit as they are. If waiting per step is too slow in use, that is a new ADR.
- Not undo instead of a click after foreign text, because a wrongly completed task can go
  unnoticed.
- Not the tile as the only check of targets, because it would give up "targets never come from
  model output".

## Consequences

- Several steps mean several queue hops, so answers take noticeably longer than in Claude
  Desktop. With two workers a long job can delay the chat; measure this in step 1.
- After reading a mail, changing a todo costs one click until a new conversation starts.
- Project of record: `gdsanger/Jeeves`, Agira project Jeeves (F32).
