# Skills

One folder per skill (ADR 0009): `SKILL.md` in the open Agent Skills format plus `jeeves.yaml`
with the Jeeves metadata. Skills are written by AI through the Jeeves MCP server and checked by
`python manage.py lint_skills`, which runs in CI as well.

```yaml
# jeeves.yaml
category: C                 # A autonomous, B compliance, C human in the loop (default for rules)
model: {provider: anthropic, model: claude-opus-5-5, effort: medium}
max_tokens: 4096
cost_limit_eur: 0.50        # optional, per run
label: Als Eingangsbeleg nach KiGis   # German, for buttons and suggestions (ADR 0027)
suggest_for: [upload]       # offered after an upload without instruction; [todo]: hand-over of a todo (needs input todo_urn, ADR 0042); [mail]: "Falsch eingeordnet?" on a mail (accepts mail_urn, requires nothing else, ADR 0060); [matter]: on a matter page (accepts matter_urn, requires nothing but matter_urn, mail_urn, options, ADR 0065)
quick_action: false         # button on the dashboard; needs an input schema without required
context_sources: [sentry_issue, search, agira_open_items, agira_projects, agira_similar]   # optional prompt sections built by code
vision: false               # true: always attach the uploaded image/PDF (else only while it has no text, ADR 0047)
input_schema: {type: object, properties: {...}, required: [...]}
result_schema: {type: object, properties: {...}, required: [...], additionalProperties: false}
actions:                    # writes, executed by code after approval, at most once
  - name: create_issue
    connection: agira       # Connection slug
    tool: create_item       # tool in the catalogue
    arguments:
      project: {from: input, path: project_id}   # targets: input, rule or value only
      title: {from: result, path: title}
      priority: {value: normal}
  - name: upload
    connection: kigis
    tool: dokument_hochladen
    arguments:
      inhalt: {from: file, path: attachment_urn}   # stored file, read as base64 when it runs
  - name: record
    connection: kigis
    tool: eingangsbeleg_erfassen
    arguments:
      dokument_id: {from: previous, path: 0.id}    # output of an earlier action (ADR 0034)
  - name: mark
    connection: {from: mailbox, path: mail_urn}    # the connection of that mail's mailbox
    tool: mark_mail
    arguments:
      mail_urn: {from: input, path: mail_urn}
```
