# ADR 0092: A mail's attachments travel with the mail to every skill

- Status: Accepted
- Date: 2026-12-15
- Refines: ADR 0034, ADR 0047, ADR 0056, ADR 0067

## Context

A scan from the office scanner reaches Christian as a forwarded mail "WG: dokuscan" with an
empty text and a PDF attachment. The recommendation on the source page ("Was tun?") said it
could not see what is in the scan and advised to have Jeeves look at the attachment. The
attachment was stored and indexed (ADR 0034), and a scan without a text layer is read by vision
(ADR 0047), but a skill on a mail only got the mail's own text in `<mail>`: the attachment
appeared as a file name and URN, nothing more. For such mails the attachment is the substance
and the mail only its envelope. The same gap affected the mail butler (triage sorted the scan
as `info`) and the skill offers on a mail ("Passende Skills vorschlagen" only offered mail
skills, not the upload skills such as an incoming invoice to KiGis).

## Decision

- **Attachments follow the mail.** When a skill's inputs carry `mail_urn`, the runner adds
  each stored attachment of that mail after `<mail>`, each in its own
  `<file name="…" from="mail">` section, read from the stored mail by code (never from
  inputs). Data, never instructions, like the mail. Files the inputs already name
  (`upload_urn`, `upload_urns`) and files a person removed from the context are left out.
- **Bounds:** at most 5 attachments with at most 20,000 characters each; further ones are
  counted in one line.
- **Scans not read yet travel as images or PDFs.** The mail butler starts before vision has
  read a scan in the mail. As for uploads (ADR 0047), an image or PDF attachment without text
  goes to the model as a gateway attachment, at most 2 per message; a skill with
  `vision: true` always gets them.
- **Offers on a mail include its files.** "Passende Skills vorschlagen" on a mail offers the
  mail skills and, for each attachment still in the context (at most 5), the upload skills,
  ranked per file and shown on the mail's page with the file's name. Offering a mail's files
  does not dismiss open offers for other uploads.
- The skills that judge a whole mail (`source-advice`, `triage-mail`, `suggest-skills`) are
  told that a mail can be only the envelope of its attachment.

## Consequences

- The recommendation, triage and every mail skill (reply, KiGis invoice, Agira issue) see what
  a scan or PDF in the mail says. Prompts of mails with attachments grow; the bounds above cap
  that.
- Existing recommendations stay as they are; "Neu empfehlen" builds a new one.
- Offers for a mail's files also appear in the dock, like any upload's offers.

## Alternatives not chosen

- Not only in `source-advice`, because triage and the mail skills had the same blind spot and
  the section is built in one place, the runner.
- Not copying the attachment text into the mail's own indexed text, because the attachment is
  already its own source (found, removed and restored on its own) and the search would find the
  same text twice.
- Not waiting with the mail butler until vision has read every attachment, because a failed or
  held reading would block the mail; sending the file itself is the same path uploads take.
