# ADR 0068: Skills are written in the Studio, in a conversation with Jeeves

- Status: Accepted
- Date: 2026-12-14
- Refines: ADR 0009 (skills on disk), ADR 0018 (tool gate), ADR 0022 (run contract), ADR 0033
  (skill drafts), ADR 0040 (context sources)

## Context

Until now a new skill came from a Claude client through the Jeeves MCP server (`lint_skill`,
`save_skill_draft`); the Studio could only accept or discard drafts. Christian wants to write a
skill right in the app: describe what it should do, let Jeeves ask back where something is open,
get a draft, review it, accept it and use it at once. Self-improvement stays two-staged (decided
13.12.): what a skill can do with existing tools is a draft Christian accepts; a missing tool or
connection is code and comes through a pull request that Christian merges.

## Decision

- **A conversation per skill** (`SkillChat`, only `jeeves.orchestration.skill_authoring`).
  "Skill mit KI erstellen" in the Studio starts it with the person's description. Each round is
  one task of the repository skill `author-skill` (`JEEVES_SKILL_AUTHOR_SKILL`, empty switches the
  feature off), one model call, at most `MAX_ROUNDS` per conversation; costs are shown.
- **The skill writes nothing.** Its input is the conversation (and, when revising, the previous
  draft with its problems and hints); its result is either up to five questions or the two files.
  Code stores the questions on the conversation, or the files as a `SkillDraft` through
  `jeeves.skills.drafts.save`, the same drafts and the same linter as over MCP. The author skill
  has no actions, is not offered anywhere and does not count as a case for the degree of
  autonomy.
- **Material comes from code**: the new context source `skill_catalogue`
  (`jeeves.skills.catalogue`) gives the format reference (`skills/README.md`), the existing skills
  with label, category, `suggest_for` and description, the tool catalogue of enabled connections
  with each tool's classification and target arguments, and the models that have a price today.
- **Code checks the draft against this instance** (`catalogue.review`), beside the linter: an
  action whose tool or connection does not exist (that is code, a pull request), a tool not yet
  classified or blocked, a read tool used as a write, a model without price, category A with
  actions, and a draft that replaces an accepted skill. These hints are shown for every open
  draft, also for drafts saved over MCP. The model's own `needs_code` / `code_needs` is shown
  beside them as its explanation; it never decides anything.
- **One automatic repair**: a draft the linter refuses, or a name that belongs to a repository
  skill, gets one more round with the problems (a "Prüfung (Code)" turn). After that the person
  sees the problems; a draft with lint problems cannot be accepted.
- **Accepting stays the person's click in the app** (`drafts.accept`, ADR 0033): the files land in
  `JEEVES_LOCAL_SKILLS_DIR`, the skill is active at once and the page says where it is offered
  (from `suggest_for` and `quick_action`). Repository skills are never written through a draft. A
  later answer in the same conversation produces a new draft that replaces the accepted skill only
  after the next accept.
- **Descriptions say when a skill fits.** The author skill writes the `SKILL.md` description as
  "what it does and when it fits (element and how to recognise it)", because suggestions are
  ranked by label and description; upload skills take an optional `instruction`, never a
  required one (`skills/README.md`).

## Consequences

- A skill without new code goes from idea to use without leaving the app. A wish that needs a new
  tool ends with a clear statement of what is missing, not with an improvised action.
- Category, targets and approvals keep coming from the skill file and the rules; a model never
  sets a target (`from: result` for a target argument stays refused when actions are resolved).
- Rejected alternative: a dedicated skill editor UI (CLAUDE.md: no skill editor), and letting
  the author skill save drafts through a tool (it would write; code does that instead).
