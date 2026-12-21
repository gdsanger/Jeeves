# ADR 0137 · A found capability is never a dead end

- Status: Proposed
- Refines: ADR 0129, ADR 0130, ADR 0136

The first check on an unclear Sentry proposal answered "Work through an unclear case" and
stopped there. That capability is the case worker, which never takes a Sentry analysis
(ADR 0101), so the person got a match they could not use and no way to collect the need.

**Code removes what cannot apply.** Before the model sees the catalogue, code drops the
capabilities it knows cannot be used on this source: for a proposal the case worker would not take
(`casework.offered` is false and no case runs), `resolve-unclear-case` is not offered. An ID the
model names anyway is not in the catalogue and the result is `unclear`.

**A match offers a next step.** Where code knows how to start the capability on the source, the
check page links there ("Fähigkeit hier nutzen"; for a proposal its "Wie weiter?" card). Otherwise
it says the capability cannot be started from here.

**The person can disagree.** A match can be collected as a gap anyway ("Trotzdem als
Funktionslücke sammeln"), with the same title or group choice and the recorded excerpt. An
unclear check keeps the person's own note (at least 12 characters) as its excerpt and can be
collected the same way; without a note there is nothing to collect. Only an explicit `override`
from the form allows it; the audit entry records `override: true`. The model still only suggests;
the person decides what counts as a gap. Christian's point on the first case: the improvement is
usually not "work the unclear case" but that the skill should not have ended unclear at all;
that is a gap only the person can name.
