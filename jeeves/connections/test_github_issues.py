"""Creating GitHub issues as a built-in tool behind the tool gate (ADR 0106)."""

import json

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from jeeves.connections.github_issues import GitHubIssueTools
from jeeves.connections.models import Connection, Tool, ToolInvocation
from jeeves.connections.tools import ToolRefused, call_tool, client_for, sync_connection_tools

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
class GitHubIssueToolTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="GitHub-Issues", slug="github-issues", kind=Connection.Kind.GITHUB_ISSUES
        )
        self.conn.set_secret("ghp_write")
        self.conn.save()
        self.sent = []

    def handler(self, request):
        self.sent.append(request)
        return httpx.Response(
            201, json={"number": 7, "html_url": "https://github.com/gdsanger/Kalle/issues/7"}
        )

    def tools(self, handler=None):
        return GitHubIssueTools(
            self.conn, http=httpx.Client(transport=httpx.MockTransport(handler or self.handler))
        )

    def test_catalogue_presets_the_repository_as_target_and_blocks_until_classified(self):
        self.assertIsInstance(client_for(self.conn), GitHubIssueTools)
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=self.tools())
        tool = Tool.objects.get(connection=self.conn, name="create_issue")
        self.assertEqual(tool.target_args, ["repo"])
        self.assertEqual(tool.classification, Tool.Classification.UNCLASSIFIED)
        with self.assertRaises(ToolRefused):
            call_tool(
                self.conn,
                "create_issue",
                {"repo": "gdsanger/Kalle", "title": "x"},
                on_behalf_of=self.user,
                client=self.tools(),
            )
        self.assertEqual(self.sent, [])

    def test_creates_one_issue_and_returns_its_number(self):
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=self.tools())
        Tool.objects.filter(connection=self.conn).update(classification="write")
        result = call_tool(
            self.conn,
            "create_issue",
            {"repo": "gdsanger/Kalle", "title": "  Export  leer ", "body": "## Anliegen"},
            on_behalf_of=self.user,
            client=self.tools(),
        )
        self.assertFalse(result.is_error)
        self.assertEqual(
            result.structured,
            {
                "repo": "gdsanger/Kalle",
                "number": 7,
                "url": "https://github.com/gdsanger/Kalle/issues/7",
            },
        )
        request = self.sent[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/repos/gdsanger/Kalle/issues")
        self.assertEqual(request.headers["Authorization"], "Bearer ghp_write")
        self.assertEqual(
            json.loads(request.content), {"title": "Export leer", "body": "## Anliegen"}
        )
        self.assertTrue(ToolInvocation.objects.get().is_write)

    def test_refuses_bad_input_and_repositories_outside_the_allow_list(self):
        tools = self.tools()
        for args, reason in (
            ({"repo": "../x", "title": "t"}, "invalid_repo"),
            ({"repo": "a/b", "title": " "}, "empty_title"),
            ({"repo": "a/b", "title": "t", "body": 3}, "invalid_body"),
        ):
            self.assertEqual(tools.call_tool("create_issue", args).structured["error"], reason)
        self.conn.config = {"repos": ["gdsanger/Jeeves"]}
        result = tools.call_tool("create_issue", {"repo": "gdsanger/Kalle", "title": "t"})
        self.assertEqual(result.structured["error"], "repo_not_allowed")
        self.assertFalse(
            tools.call_tool("create_issue", {"repo": "GDSanger/jeeves", "title": "t"}).is_error
        )
        self.assertEqual(len(self.sent), 1)

    def test_github_errors_become_codes(self):
        for status, reason in ((403, "forbidden"), (404, "not_found"), (422, "http_error")):
            tools = self.tools(lambda r, s=status: httpx.Response(s, json={}))
            result = tools.call_tool("create_issue", {"repo": "a/b", "title": "t"})
            self.assertEqual(result.structured["error"], reason)
