# ADR 0093: A Sentry analysis can be taken over as a support case, with code research

- Status: Accepted
- Date: 2026-12-15
- Refines: ADR 0040, ADR 0041, ADR 0057, ADR 0078

## Context

The skill `sentry-to-agira` (ADR 0040) sees the Sentry issue, the context and open Agira items,
but not the source code. For an error like an unobserved `NavigationException` in a Blazor
component the proposed issue is plausible, yet mostly hypothesis ("es fehlt der Code von
Documents.razor"). The code research of the support area (ADR 0057, 0083) reads exactly that
code, read-only, in the repository the support rules name for the product. Until now the only
way from one to the other was to copy the text into a new support case by hand.

## Decision

- **"Als Support-Fall übernehmen"** on an open `sentry-to-agira` proposal (pending or unclear),
  in `jeeves.orchestration.sentry.take_over`. Code writes the case's request from the Sentry
  data of the run's inputs (short id, title, project, culprit, link) and, when there is one,
  the analysis (title, description), marked as hypothesis to be checked in the code. The
  product the analysis named is passed as the case's product; the support rules match on it as
  for every case (ADR 0086). No model chooses a target.
- **One open case per Sentry issue** (`SupportCase.sentry_issue`, origin `sentry`). A second
  take-over leads to the open case.
- **The proposal closes** with a note naming the case (rejected, or dismissed if unclear), so
  the Agira issue comes from the case only and never twice. The Sentry notice stays stepped
  back, because its analysis exists (ADR 0041).
- **"… und Code recherchieren"** is the same click plus the research: the case carries
  `research_on_ready`, and code starts the research once, right after the first successful
  analysis. The flag is cleared before starting, so "Neu ausarbeiten" never starts a second
  research. If the analysis gave no question for the code, a fixed one written by code is
  used. If the research cannot start (no rule with `github_repo`, not configured), the case
  says why in its conversation. The button is only shown when the research is set up. Price,
  budget and the session cap stay those of ADR 0057.
- **"In Sentry als gelöst markieren"** (ticked by default, shown only when Sentry's
  `update_issue` is classified *write* and has `issueId` and `status`): the same click resolves
  the issue in Sentry, so it leaves the Sentry list and the notice. It is one category C
  proposal (`sentry-resolve`, linked to the case) with one declared action whose arguments all
  come from code: the short id of the run, `status: resolved`, the organization from the
  connection's config. The person's click in the app is its approval; the tool gate and the
  daily write limit apply, a refused write stays visible on the proposal and is never retried.
  This replaces "Sentry-Ignorieren bewusst noch nicht" (ADR 0041) for this path only. If the
  error comes back, Sentry marks it as a regression and the watch raises a new notice.

## Consequences

- From a hypothetical Sentry analysis to an issue with places in the code is one click; the
  drafts, follow-up questions and "Ergebnis in Issue übernehmen" of the support area apply.
- The product named by the Sentry analysis must match a support rule's product for the
  research; otherwise the case points to creating the rule, as before.
- Resolving in Sentry happens before the code confirmed the cause. That is intended: the case
  holds the work now, and a recurrence comes back as a regression.
- Not done: taking over a Sentry notice directly (before any analysis), and starting the
  research automatically for any Sentry error. Both would spend tokens without a person's
  decision on the concrete case.
