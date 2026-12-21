# ADR 0136 · Check a capability from an unclear proposal

- Status: Proposed
- Refines: ADR 0075, ADR 0129

An unclear proposal is often the place where the person notices that Jeeves lacks something:
a Sentry analysis ends with "nicht actionable", a skill cannot decide. Until now the capability
check (ADR 0129) started only from a case, a support case or a matter, so the way to an
improvement (gap → observation → assessment → improvement → GitHub issue → agents) needed a
detour through a support case or a matter.

An owned proposal is therefore a fourth source of the capability check (`proposal`,
`jeeves:proposal:<id>`). The "Wie weiter?" card of an open unclear proposal links to the check
("Fehlt Jeeves etwas?"); a closed proposal that already has a check links to it. The evidence is
built by code: the proposal's title and summary, and the reasoning of its skill run or the summary
of its agent run, only if that run belongs to the same person, plus the person's optional note.
Everything else is unchanged: the model only suggests, a gap needs a verbatim excerpt, a person
confirms it before it is collected, and the proposal stays open. The check neither closes nor
changes the proposal and starts nothing else.

Not done: a check started without a click, a check on pending proposals from the card (the link
is offered only where Jeeves was unsure), and an improvement prepared without the existing
confirmation steps.
