# ADR 0067: Jeeves offers the skills that fit an element, words are optional

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0027, ADR 0042, ADR 0056, ADR 0061

## Context

Christian asked where it is decided *when, where and how* a skill may be used, and whether a
hard assignment is always sensible. His example: to archive a private invoice he had to type
"archivieren" into the upload bar *and* pick `archive-private`; without words the form refused
("Für einen Skill brauche ich eine Anweisung"). Jeeves could just as well look at the file (or
mail, or todo), compare it with the skills and suggest what fits.

What existed: skills declare `suggest_for` (`upload`, `mail`, `todo`); an upload without a skill
got every upload skill as a suggestion, ordered by `upload-suggestions` (ADR 0027). The words
typed without a skill were dropped, mails had no suggestions outside "Falsch eingeordnet?"
(ADR 0060), and todo hand-overs were never ranked.

## Decision

- **Two levels.** `suggest_for` stays the declared filter of where a skill *may* be offered
  (with `JEEVES_SKILLS_DISABLED` applied, ADR 0063). Within it a model judges which skills fit
  the element. A hard mapping per document type is not introduced.
- **One ranking skill for every element**: `suggest-skills` replaces `upload-suggestions`
  (`JEEVES_SUGGESTION_SKILL`, default `suggest-skills`). It gets `kind` and the element's URN
  (`upload_urn`, `mail_urn`, `todo_urn`), so the runner hands it the element's text in its own
  section, plus each candidate's label and SKILL.md description. The description is the
  "when does it fit" of a skill; no extra field.
- **Fit per candidate**: the ranking returns `fit` (`good`, `possible`, `unlikely`) and a reason.
  Code stores it on `Suggestion.fit`, sorts `unlikely` behind the others and leaves those out of
  the dock and the todo list; the source page shows them folded away under "passen eher nicht".
  The ranking never adds, removes or starts a suggestion; unknown names and fits are ignored.
- **Words are optional.** A skill picked in the upload bar runs without words; its label stands
  in, as for every accepted suggestion. Words typed without a skill guide the ranking
  (`instruction`, "the strongest hint") and reach the chosen skill as its instruction, only for
  skills whose input schema lets `instruction` through. They never pick a skill by themselves:
  nothing runs before a click.
- **Mails**: a mail's source page offers "Passende Skills vorschlagen" (skills with
  `suggest_for: [mail]`, input `mail_urn` only, built by code), with an optional hint. Mail
  offers stay on that page; the dock shows upload offers only, and a new upload dismisses only
  older upload offers.
- **Todos**: the hand-over offers are ranked like the others once there are two or more
  candidates.
- Approvals, categories and the degree of autonomy are untouched: an accepted suggestion is an
  ordinary user task, its writes are proposals decided by `jeeves.rules`.

## Consequences

- An instance that set `JEEVES_SUGGESTION_SKILL=upload-suggestions` in its environment must drop
  the line (or set `suggest-skills`); otherwise the ranking task fails and suggestions keep
  their declared order.
- One small Haiku call per ranking, as before; now also on a mail's request and for todos with
  two or more hand-over skills.
- New kinds (e.g. Vorgänge) plug in through `candidates_for(kind)` and `offer(...)` with
  `ranking_inputs={"kind": ...}`.

## Rejected

- Not a hard skill mapping per document type, because the same kind of file (an invoice) needs
  different skills depending on who it is addressed to; the model sees that, a table does not.
- Not letting the model pick from *all* skills, because `suggest_for` is what keeps helper skills
  and skills that need other inputs (a todo, a matter) away from an element they cannot handle.
- Not starting a `good` fit automatically, because nothing runs before a person's click
  (ADR 0027); autonomy stays a matter of rules.
