# ADR 0074: Mail from the chat is sent through Jeeves, from the right mailbox, after approval

- Status: Proposed
- Date: 2026-12-14
- Refines: ADR 0018, ADR 0033, ADR 0035, ADR 0055, ADR 0056, ADR 0073

## Context

Christian writes mail from several mailboxes in several Microsoft 365 tenants: private and
Perculasoft (`m365ca`), GDS (`m365gds`). Claude (chat) can connect to only one Microsoft 365 app
registration, so a mail Christian works out with Claude goes out from the wrong account, or is
copied by hand into Outlook. Jeeves already holds one connection per tenant, each mailbox with
its signature and its default context labels, and Claude reaches Jeeves through the connector
"Angerlabs MCP" (ADR 0033).

Until now every new mail and every forward from Jeeves was only a draft (ADR 0055, ADR 0056);
only a reply to the sender was sent. For a mail from the chat that means three steps in three
places: write it in Claude, approve it in Jeeves, send the draft in Outlook.

## Decision

- **One MCP tool, `propose_mail`, plus `list_mail_senders`.** Claude passes the kind (`new`,
  `reply`, `forward`), the plain-text body it wrote with Christian, and for a new mail or a
  forward the one recipient and (new mail) the subject. `jeeves.orchestration.outgoing_mail` is
  the only place that builds such a proposal.
- **The mailbox is chosen by code, never guessed.** A reply or forward goes out from the mailbox
  the mail arrived in. Otherwise a named sender (mailbox address or URN), else a context label
  (`privat`, `perculasoft`, `gds` …) or a matter's labels, matched against the mailboxes'
  default contexts (`Mailbox.contexts`). No match or more than one is an error listing the
  candidates, and the tool's hint tells Claude to ask Christian. A named sender or context that
  contradicts the mail's mailbox is refused, not overridden.
- **Recipient.** A reply goes to the mail's sender, as before (Graph takes it from the mail). For
  a new mail or a forward it is the one address Christian gave in the chat, passed by the MCP
  call made with his token; Jeeves' own models never set it. The proposal page shows sender,
  recipient and subject first, above the editor.
- **Sent after approval, once.** The proposal is category C, fixed (no rule lowers it: sending
  cannot be undone). Christian checks it in the app, may edit the body as HTML (ADR 0073), and on
  approval Jeeves sends it: two new built-in tools `send_mail` (Graph `sendMail`, one
  recipient, no file, no copy, kept in Sent Items) and `send_forward` (Graph `/forward`, one
  recipient), plus the existing `reply_to_mail`. The mailbox's signature is appended by code.
  They are behind the tool gate like every write: blocked until classified, counted against the
  connection's daily write limit, never retried.
- **The Graph allow-list grows by exactly these two writes**, each checked for one recipient and
  no other recipient fields; `sendMail` also requires `saveToSentItems: true` and no attachment.
  `/messages/{id}/send`, reply-all and anything with Cc/Bcc stay refused.
- **MCP still approves nothing.** `propose_mail` only creates a proposal and returns its link;
  approving stays in the app (contract tests). An identical second call returns the open
  proposal instead of a second one.

## Consequences

- After the deploy, "Werkzeuge abrufen" on each Microsoft 365 connection and classify
  `send_mail` and `send_forward` as *write*; until then `propose_mail` answers that the tool is
  not set up.
- The mailboxes need their default contexts in the admin (e.g. `privat`, `perculasoft`, `gds`),
  otherwise only a named sender works.
- Sending is now possible for a new mail and a forward, but only from a chat mail Christian
  approved; skills still save drafts (`draft_mail`, `forward_mail`), nothing changes for them.
- Rejected: Claude sending directly without approval (breaks "every write is approved in the
  app"); a skill run to rewrite the text (a second model call for text Christian already agreed
  on in the chat); a second Microsoft 365 connector in Claude per tenant (Claude allows one).
