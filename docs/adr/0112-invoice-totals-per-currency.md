# ADR 0112: Open invoice totals per currency, never added across currencies

- Status: Proposed
- Date: 2026-12-20
- Refines: ADR 0046, ADR 0080

## Context

The KiGis tile and the morning briefing showed one "open" and one "overdue" sum. Both added
every invoice's open amount and printed "€" behind it, whatever its currency. The parser
filled a missing `waehrung` with "EUR". An invoice of USD 500 due tomorrow next to EUR 1,000
overdue showed as "1.500,00 €" open, which is a number nobody owes.

KiGis today sends `waehrung` on every entry of `belege_suchen` (and only invoices in EUR are
imported), but its tool contract does not promise a default for a missing value.

## Decision

- **One group per currency.** `dashboard.invoice_totals()` groups the open invoices by their
  normalized ISO code (trimmed, upper case, three letters), with `Decimal`: invoice count,
  open sum, overdue count, overdue sum. The open amount is KiGis' `offener_betrag` (partial
  payments already taken off), else `summe_brutto`, as before. Order: EUR, other codes
  alphabetically, missing last.
- **A missing currency is flagged, not guessed.** `notices.currency_code()` never defaults; an
  invoice without a valid code stores `currency: ""`, forms its own group and is named on the
  tile ("Währung fehlt", "n Rechnungen ohne Währung … bitte in KiGis prüfen") and in the
  briefing. A draft notice says "Währung fehlt" instead of "€".
- **The same groups everywhere.** The tile, the stored briefing (`kigis.totals`,
  `kigis.overdue_totals`, `kigis.currency_missing`), its page and its plain-text mail are all
  built from `invoice_totals()`; the overdue line names only the currencies that have
  something overdue.
- **No conversion.** Amounts in different currencies are listed side by side
  ("1.000,00 € + 500,00 USD"), never added or converted. Exchange rates are out of scope for
  now.
- **Old briefings stay readable.** A briefing stored before this decision holds
  `invoice_sum`/`invoice_overdue_sum` in euros; page and text render that shape as it was
  written. Nothing is migrated.

## Consequences

- Notices already stored keep their `currency` ("EUR", filled by the old default) until the
  next poll re-reads them; that is right for today's KiGis data.
- A total across currencies, if ever wanted, needs a rate source and its own decision.
