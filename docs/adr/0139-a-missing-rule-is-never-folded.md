# ADR 0139 · A missing rule target is never folded away

- Status: Proposed
- Refines: ADR 0041, ADR 0051

## Context

Targets come only from rules (ADR 0023). When a skill does its work but no rule gives a target,
the runner ends with `missing_rule_target` and an unclear proposal without actions. For Sentry
the proposal page showed the card "Regel fehlt" (ADR 0041). For every other skill it did not.

Worse, a step of an agent that ended like this was folded into the agent's own unclear proposal
(ADR 0051). On the ISARtec instance the mail butler called `mail-to-agira-issue` for a mail about
the product Phoenix: the issue was worked out cleanly, no rule named the Agira project for
Phoenix, and the proposal disappeared as "Zusammengeführt" with "Keine Aktionen". Nothing told
the person that a rule of theirs was missing.

## Decision

A proposal whose skill run ended with `missing_rule_target` is not an unclear case: the result
is there, the person's rule is missing.

- It is never folded into an agent's proposal; it stays open under "Braucht dich" on its own.
- Its page shows "Regel fehlt" for every skill (`jeeves.orchestration.missing_rules`), with a
  link to the rule form prefilled by code: the skill, one condition (the Sentry project, else
  the product the result names, else none) and every rule target the skill's actions need,
  set to 0 for the person to fill in.
- "Neu analysieren" runs the same skill with the same inputs. An open proposal closes as
  "Erledigt"; a proposal folded before this change can be analysed again once, so such a case
  can still be saved. Sentry keeps its own "Neu analysieren" (ADR 0040).

Nothing writes a rule: the person saves it in the admin.

## Not done

A target chosen on the card (targets stay rules, not one-off choices), a rule created without the
admin form, and reopening old folded proposals in bulk.
