"""A skill's GitHub issue action goes to the connection of the repository's owner (ADR 0106)."""

from django.test import TestCase

from jeeves.connections.models import Connection, Tool
from jeeves.skills.definition import ActionSpec, ArgumentSource
from jeeves.skills.runner import ActionResolutionError, resolve_action


class RepoOwnerConnectionTests(TestCase):
    def conn(self, slug, **config):
        c = Connection.objects.create(
            name=slug, slug=slug, kind=Connection.Kind.GITHUB_ISSUES, config=config
        )
        Tool.objects.create(
            connection=c,
            name="create_issue",
            schema_hash="x",
            classification=Tool.Classification.WRITE,
            target_args=["repo"],
        )
        return c

    def test_skill_action_goes_to_the_owners_connection_from_the_rule(self):

        self.conn("github-issues", owners=["gdsanger"])
        self.conn("github-gds", owners=["GDS-Crypto-SERVICES"])
        spec = ActionSpec(
            name="create_issue",
            connection="",
            tool="create_issue",
            arguments={
                "repo": ArgumentSource("rule", "github_repo"),
                "title": ArgumentSource("result", "title"),
            },
            connection_from="github_repo",
            connection_by="repo_owner",
        )
        action = resolve_action(
            spec,
            inputs={},
            result={"title": "Fehler"},
            targets={"github_repo": "GDS-Crypto-SERVICES/Trader"},
        )
        self.assertEqual(action["connection"], "github-gds")
        self.assertEqual(action["arguments"]["repo"], "GDS-Crypto-SERVICES/Trader")
        with self.assertRaises(ActionResolutionError) as ctx:
            resolve_action(spec, inputs={}, result={"title": "x"}, targets={})
        self.assertEqual(ctx.exception.reason, "missing_rule_target")
        with self.assertRaises(ActionResolutionError) as ctx:
            resolve_action(
                spec, inputs={}, result={"title": "x"}, targets={"github_repo": "fremd/Repo"}
            )
        self.assertEqual(ctx.exception.reason, "unknown_connection")
