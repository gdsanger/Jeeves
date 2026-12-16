# ADR 0094: Upload offers judge the content and include the matters a file may belong to

- Status: Accepted
- Date: 2026-12-15
- Refines: ADR 0027, ADR 0047, ADR 0067, ADR 0076

## Context

Christian uploaded a scan ("20260829123823_001.pdf") and the dock offered, as for every file
before, "Privat archivieren", "Als Eingangsrechnung nach KiGis" and "Als Ausgangsrechnung nach
KiGis", each with only the file name below it. The intent of ADR 0067 was that Jeeves looks at
the file and then offers what makes sense. Three things stood in the way:

- The ranking was queued in the same request as the upload, next to the index job. It usually
  ran before the text was extracted, and for a scan long before vision had read it: it judged
  a file name.
- The dock showed the suggestions at once, unranked, in declaration order, and never refreshed.
  What the ranking found later (reason, "Passt gut", "eher nicht") was only visible after a
  reload. In practice: always the same three.
- Whether the file belongs to an open matter was never checked for uploads; ADR 0076 compares
  only new mails with the matters.

## Decision

- **Rank after reading.** An upload's offers are ranked once Jeeves knows the content: by the
  index job when the file has text or nothing to read, by the end of the vision reading for an
  image or scan (also when the reading fails: then the ranking gets the file attached). If the
  upload was already read (a file Jeeves holds), it is ranked at once. A ranking already on its
  way is not queued twice.
- **The dock says that it is looking.** While an upload is not read or its ranking runs, the
  dock shows "Ich sehe mir „…“ an …" instead of the unranked list and polls a small partial
  every 3 seconds. After `JEEVES_SUGGESTION_WAIT_SECONDS` (default 180) it shows the offers
  anyway, so a reading held by the emergency stop or a stuck job hides nothing for good. A
  failed ranking shows the unranked offers.
- **Matters by topic.** Once read, a file uploaded through the dock is compared with the open
  matters exactly like a new mail (ADR 0076: code, embedding similarity, threshold and count
  from the same settings, only a suggestion). The dock offers "Zum Vorgang „…“" next to the
  skills; the "Vorgänge" card lists it too. Files uploaded on a matter, mail attachments and
  support files are not compared (they have no offer in the dock).
- **"Nur ablegen"** replaces "Keiner davon": the file is already stored and in the context;
  the button only closes the offers. If the ranking finds no skill fitting, the dock says so
  and offers only that (and a matter, if one fits).
- The ranking skill is told that a file's name says nothing and that its content decides.

## Consequences

- An upload's offers appear a few seconds later (a scan: after vision), with reasons.
- Matter suggestions for uploads use the mail settings (`JEEVES_MATTER_TOPIC_*`); if the
  embedding host is down when the file is read, no matter is suggested for it (no retry).
- Nothing runs before a click, the model still only ranks declared candidates, and the matter
  is never attached without the person.
