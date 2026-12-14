# ADR 0073: Mail bodies are edited as HTML before approval; a refused proposal can be proposed again

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0018, ADR 0034, ADR 0041, ADR 0055, ADR 0056

## Context

A skill writes the body of a reply, reply draft, forward or new draft as plain text. Before
approval the only way to change it was "Korrigieren": the action's arguments as raw JSON, with
`\n` for every line break. That is how Christian replaced a `[Termin]` placeholder on
2026-12-14, and it is no way to write a mail. Since PR 65 the plain text already reaches Graph
as HTML (escaped, `<br>` per line break), because Graph puts `comment` into the HTML body.

The same day the approved reply was refused by the tool gate with `daily_write_limit`: the
connection `m365gds` had used its 20 write calls of the day (the default of
`Connection.daily_write_limit`), mostly the mail butler's autonomous `mark_mail` per incoming
mail. Nothing was sent, but the proposal ended as "Fehlgeschlagen" with no way back other than
running the skill again.

## Decision

- **An HTML editor for every pending mail action.** Actions of a Microsoft 365 connection with
  `reply_to_mail`, `draft_reply`, `forward_mail`, `draft_mail` or `draft_mail_with_file`
  (`m365_tools.MAIL_BODY_ARGS`) show their body in a small WYSIWYG editor on the proposal page:
  bold, italic, underline, lists, quote, link, remove formatting. No package and no build step
  (`static/jeeves/mail_editor.js`, a `contenteditable` area); pasting inserts plain text.
  "Speichern und freigeben" saves and approves in one click; the plain "Freigeben" button is
  hidden on such proposals, so an edit is never lost by approving the old version.
- **What the person saw is what is sent.** `approvals.correct_mail_body` stores the edited body
  as the action's `html` argument and its plain version (`mail_html.to_text`) in `text` (or
  `comment`). It goes through `correct`, so the fingerprint changes; it applies only to the
  version the person saw (`expected_fingerprint`). The mail tools send `html` when it is there,
  else the skill's plain text exactly as before; the mailbox's signature is appended by code
  in both cases. A new draft with `html` is saved as `contentType: HTML`, without it as `Text`
  (unchanged). Targets (mail, mailbox, recipient) are never part of the edit.
- **HTML is sanitized by code, on every path.** `jeeves.connections.mail_html.sanitize`
  (allow-list via `nh3`): `p br div strong b em i u s ul ol li blockquote h3 h4 a`, only `href`
  on links, only `http`, `https` and `mailto`. Everything else (scripts, styles, event handlers,
  images, iframes, comments, other attributes) is dropped. It runs when the edit is saved,
  again in the tool right before Graph, and again when the app shows the body (filter
  `mail_html` in `jeeves.web.templatetags.jeeves_text`, the one place besides Markdown that
  renders HTML, ADR 0041).
- **A model never writes `html`.** It is set only by a person's edit; no skill or agent maps an
  `html` argument (contract test). A model's text stays plain and is escaped.
- **A plain correction wins over an older HTML edit.** Changing `text`/`comment` through the
  JSON "Korrigieren" drops a stored `html`, otherwise the old edit would be sent.
- **The tool schemas changed** (optional `html` on the five mail tools). After the next
  "Werkzeuge abrufen" these tools are unclassified and blocked until a person classifies them
  again (ADR 0018, ADR 0037). Calls work until then; the stored schema is not used to validate.
- **A refused proposal can be proposed again.** When the first action was refused by the tool
  gate before leaving Jeeves (`daily_write_limit`, `connection_disabled`, `unknown_tool`,
  `unclassified`, `blocked`, `removed`) and no action may have written, the page offers
  "Erneut zur Freigabe vorschlagen". `approvals.repropose` creates a new pending proposal with
  the same category and actions (`Proposal.retry_of`, one-to-one, so only once); the failed one
  stays as it is and links to it. It needs a new approval. "A failed action is never retried"
  stays true: this is a new proposal, as that rule requires, and only for actions that never
  ran. A proposal whose action errored or ran is never offered again.
- **The limit itself is not changed by code.** It stays a setting per connection in the admin
  ("Schreibaktionen pro Tag"), decided by Christian. The page names it when it was the reason.

## Alternatives

- A full editor package (TinyMCE, Quill, Trix): not chosen. A build step or a large vendored
  file for six buttons; the server sanitizes anyway, so the editor only formats.
- Markdown in a textarea, rendered to HTML: not chosen. Christian asked for a WYSIWYG editor,
  and a mail's recipients see the result, not the syntax.
- Detecting HTML in `text` instead of a separate `html` argument: not chosen. Ambiguous for any
  text with `<`, and it would change what a skill's plain text means.
- Retrying the refused execution of the same proposal: not chosen. It breaks "every executed
  action has exactly one `ActionExecution` row" and the approval's meaning; a new proposal with
  a new click keeps both.
- Not counting `mark_mail` against the daily limit: not chosen here. The limit is a safety net
  for every write; whether categorising should be exempt or the limit higher is Christian's
  setting, not a code change in this PR.
