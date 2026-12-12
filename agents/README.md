# Agents

One folder per agent (ADR 0025): `AGENT.md` with frontmatter (`name`, `description`) and the
goal and instructions as body, plus `agent.yaml` with the Jeeves metadata. Checked by
`python manage.py lint_agents`, which runs in CI as well.

An agent pursues a goal over several steps. Each step its model chooses one of its skills and
the skill's inputs, or finishes. It never writes itself: skills return results and proposals,
and every write still goes through rules, approvals and the action executor. Targets in those
actions come from the task's own inputs, never from inputs the agent's model chose.

```yaml
# agent.yaml
runtime: jeeves            # own step loop through the AI gateway (only runtime for now)
model: {provider: anthropic, model: claude-opus-5-5, effort: medium}
max_tokens: 4096
skills: [triage-mail, create-issue]     # the only skills it may use
triggers:
  events: [mail.received]  # one task per accepted event of this type
  schedule: "0 7 * * 1-5"  # cron, Europe/Berlin; synced by `manage.py sync_schedules`
limits:
  max_steps: 8             # default 8, max 30
  cost_limit_eur: 1.00     # optional, per run (agent model plus its skill runs)
input_schema: {type: object, properties: {...}}   # optional, default: any object
label: Morgen-Briefing     # German, for the quick action button
quick_action: true         # button on the dashboard (runs without inputs)
```
