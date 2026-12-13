# ADR 0058: Preview a KiGis invoice draft and send it after approval

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0054, ADR 0038

## Context

Since ADR 0054 a KiGis invoice draft shows under "Braucht dich", but to look at it and send it
Christian still has to open KiGis. KiGis already offers everything through MCP: `beleg_vorschau`
(watermarked PDF of a draft, short-lived link), `beleg_abrufen` (with `versand`: recipients, blind
copy, subject and cover text KiGis would use) and `beleg_senden` (finalises the draft, assigns
the number, creates the final PDF and mails it).

## Decision

- Code only, no model, in `jeeves.orchestration.kigis_drafts`, started by the person's click on
  a `kigis-drafts` notice:
  - **"Ansehen (PDF)"**: calls `beleg_vorschau` (classified read) for the notice's document id
    and redirects to the link KiGis returns (http(s) only). The link is not stored.
  - **"Festschreiben und senden …"**: calls `beleg_abrufen` (read) and creates one proposal with
    one declared action `beleg_senden(beleg_id, bestaetigt=true, betreff, text)` on connection
    `kigis` (the tool classified write). The document id comes from the notice. Jeeves passes
    no recipient: KiGis mails to the addresses it keeps for the customer. What KiGis said
    (recipients, blind copy) is kept on the action as `shown` and displayed; subject and cover
    text are KiGis' suggestion and correctable before approval ("Korrigieren").
- **Category C, fixed.** Rules may add contexts, but no rule lowers the category: a sent invoice
  cannot be called back. `bestaetigt=true` is the approval in the app, not a model's choice.
- Without a recipient in KiGis, or if the document is no longer a draft, no proposal is created;
  the person fixes it in KiGis.
- One proposal per draft: while it is pending, approved or executed the notice steps back
  (`notices.kigis_drafts_handled`), like a Sentry notice (ADR 0041). A rejected, expired or
  failed proposal brings the notice back, and a new proposal can be prepared. After sending,
  KiGis no longer lists the draft and the notice resolves.
- The proposal page shows a "Versand aus KiGis" section (to, blind copy, subject, cover text)
  and the preview button.

Not chosen: a skill with a model, because there is nothing to judge; a reconciler that proposes
every draft automatically, because the notice already asks and a second entry per draft would be
noise; "Nur festschreiben" as a second action, because Christian wants the invoice sent and
`beleg_senden` finalises anyway; storing the PDF in Jeeves, because the preview is KiGis' and
changes with every edit of the draft.

## Consequences

- Setup: on connection `kigis` "Werkzeuge abgleichen", classify `beleg_vorschau` and
  `beleg_abrufen` as read and `beleg_senden` as write. Sending counts against the daily write
  limit.
- If sending fails after KiGis finalised the draft, the document stays finalised (KiGis' rule);
  the failed proposal shows it, and the rest is done in KiGis.
