# ADR 0128 · Machine-readable product capabilities

- Status: Proposed

A future workflow will compare what a case needed with what Jeeves already supports. The skill and
tool definitions describe individual building blocks. The capability catalogue names user outcomes
and connects each one to its implementation and declared prerequisites.

Keep stable capability IDs and their descriptions in
[config/capabilities.yaml](../../config/capabilities.yaml). Update the manifest when changing a
listed workflow. The first version covers 13 workflows. An absent capability ID means the catalogue
has no entry for it. It is insufficient evidence of a product gap on its own.

The orchestration layer validates all shipped references and reads enabled skills, valid agents and
locally classified tools at export time. All tools in one requirement group must be present on the
same enabled connection, with the specified classifications. The result uses one status flag,
`prerequisites_met`, and includes structured `unmet` reasons. The flag only covers the declared
prerequisites. Service health, mailbox and case permissions, model configuration and action approvals
are resolved by the existing workflows at execution time.

Run `python manage.py list_capabilities` for JSON or add `--check` to validate the manifest without
a database. The test suite checks the shipped references and the handling of disabled prerequisites.
The catalogue contains metadata only. It never calls a model or an external tool.
