# ADR 0041: Readable skill results, one entry per Sentry error, discarding noise

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0024, ADR 0036, ADR 0040

## Context

The first real Sentry analyses (ADR 0040) showed three problems: the proposal page showed the
skill result as raw JSON with `\n`; after "Analysieren" one error stood twice under "Braucht
dich" (notice and proposal); and an error with nothing to do (scanner traffic hitting
`ALLOWED_HOSTS`) could only be closed with "Erledigt", which left the Sentry notice standing.

## Decision

- **Readable results:** the proposal page shows each field of the skill result as a labelled
  row; long text is rendered as Markdown (headings, paragraphs, lists, code, bold). The renderer
  is a small template filter (`jeeves.web.templatetags.jeeves_text`) that escapes everything
  first, so model output cannot inject markup; links stay plain text. The raw JSON stays
  available in a collapsed block. This applies to every skill, not only Sentry.
- **One entry per error:** a Sentry notice steps back as soon as its short id has an analysis
  queued or running, or a proposal from `sentry-to-agira` (open or decided). Open: the proposal
  is the entry. Decided (issue created, rejected, discarded): nothing remains. If Sentry
  resolves the issue while the proposal is open, the proposal stays and shows "In Sentry
  gelöst".
- **Discard:** "Verwerfen: nichts zu tun" on a Sentry proposal closes it (note "Verworfen: nichts
  zu tun.") and dismisses the notice; "Verwerfen" on a Sentry notice dismisses it without an
  analysis. `Notice.dismissed_at` keeps it out of "Braucht dich" while Sentry keeps listing the
  issue; if Sentry resolves it and it comes back later (regression), it is a new situation and
  the notice returns. Nothing is written to Sentry.
- **Re-analyse:** an unclear Sentry proposal (e.g. no rule for the Sentry project yet) offers
  "Neu analysieren": it closes the proposal and starts a new run, while Sentry still lists the
  issue.

Not chosen: ignoring the issue in Sentry (`update_issue`) on discard, because it is a write that
would need its own declared action and classification; it can follow if dismissing in Jeeves
alone proves too little. A Markdown package (plus sanitiser) for the small subset skills write.

## Consequences

- Migration adds `Notice.dismissed_at`. Audit: `orchestration.notice_dismissed`.

## Addendum: a missing rule is fixed by creating the rule

When a Sentry proposal lacks its Agira target because no rule matches the Sentry project, the
proposal page says so and links to the admin form for a new rule, prefilled with skill and
condition (`input.sentry_project eq <slug>`); Christian fills in project and type and then
uses "Neu analysieren". Choosing the target directly on the proposal was built and rejected
(Christian, 2026-12-13): AI First stays manageable only if every target comes from a rule.
