"""Dispatching the agent workflow as a built-in tool behind the tool gate (ADR 0135)."""

import json

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.connections import github_actions
from jeeves.connections.github_actions import GitHubActionTools
from jeeves.connections.models import Connection, Tool
from jeeves.connections.tools import ToolRefused, call_tool, client_for, sync_connection_tools

KEY = Fernet.generate_key().decode()
REPO = "gdsanger/Jeeves"


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY], JEEVES_IMPROVEMENT_GITHUB_REPO=REPO)
class GitHubActionToolTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")
        self.conn = Connection.objects.create(
            name="GitHub-Agent",
            slug="github-actions",
            kind=Connection.Kind.GITHUB_ACTIONS,
            config={"repo": REPO},
        )
        self.conn.set_secret("ghp_actions")
        self.conn.save()
        self.sent = []
        self.response = httpx.Response(200, json={"workflow_run_id": 4711})

    def handler(self, request):
        self.sent.append(request)
        return self.response

    def tools(self):
        return GitHubActionTools(
            self.conn, http=httpx.Client(transport=httpx.MockTransport(self.handler))
        )

    def dispatch(self, **overrides):
        arguments = {"repo": REPO, "role": "plan", "issue": 42, "pull": 0, **overrides}
        return self.tools().call_tool("dispatch_agent", arguments)

    def test_catalogue_presets_all_four_targets_and_blocks_until_classified(self):
        self.assertIsInstance(client_for(self.conn), GitHubActionTools)
        sync_connection_tools(self.conn, on_behalf_of=self.user, client=self.tools())
        tool = Tool.objects.get(connection=self.conn, name="dispatch_agent")
        self.assertEqual(tool.target_args, ["repo", "role", "issue", "pull"])
        self.assertEqual(tool.classification, Tool.Classification.UNCLASSIFIED)
        with self.assertRaises(ToolRefused):
            call_tool(
                self.conn,
                "dispatch_agent",
                {"repo": REPO, "role": "plan", "issue": 42, "pull": 0},
                on_behalf_of=self.user,
                client=self.tools(),
            )
        self.assertEqual(self.sent, [])

    def test_sends_only_fixed_workflow_ref_and_three_inputs(self):
        result = self.dispatch(role="review", pull=7)
        self.assertFalse(result.is_error)
        (request,) = self.sent
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            str(request.url),
            f"https://api.github.com/repos/{REPO}/actions/workflows/jeeves-agent.yml/dispatches",
        )
        self.assertEqual(request.headers["X-GitHub-Api-Version"], "2026-03-10")
        self.assertEqual(request.headers["Authorization"], "Bearer ghp_actions")
        self.assertEqual(
            json.loads(request.content),
            {"ref": "main", "inputs": {"role": "review", "issue": "42", "pull": "7"}},
        )
        self.assertEqual(
            result.structured,
            {
                "repo": REPO,
                "role": "review",
                "issue": 42,
                "pull": 7,
                "run_id": 4711,
                "url": f"https://github.com/{REPO}/actions/runs/4711",
            },
        )

    def test_only_a_positive_integer_run_id_counts(self):
        for body in (
            {"workflow_run_id": 0},
            {"workflow_run_id": -3},
            {"workflow_run_id": True},
            {"workflow_run_id": "4711"},
            {"workflow_run_id": 4711.0},
            {"workflow_run_id": None},
            {"html_url": "https://github.com/x/y/actions/runs/1"},
            [4711],
        ):
            with self.subTest(body=body):
                self.response = httpx.Response(200, json=body)
                result = self.dispatch()
                self.assertTrue(result.is_error)
                self.assertEqual(result.structured, {"error": "bad_response"})
        self.response = httpx.Response(200, content=b"not json")
        self.assertEqual(self.dispatch().structured, {"error": "bad_response"})

    def test_other_answers_are_errors_and_never_retried(self):
        for status, reason in ((204, "http_error"), (401, "forbidden"), (404, "not_found")):
            with self.subTest(status=status):
                self.sent.clear()
                self.response = httpx.Response(status)
                self.assertEqual(self.dispatch().structured, {"error": reason})
                self.assertEqual(len(self.sent), 1)

        def broken(request):
            raise httpx.ConnectError("down", request=request)

        tools = GitHubActionTools(
            self.conn, http=httpx.Client(transport=httpx.MockTransport(broken))
        )
        result = tools.call_tool(
            "dispatch_agent", {"repo": REPO, "role": "plan", "issue": 1, "pull": 0}
        )
        self.assertEqual(result.structured, {"error": "unreachable"})

    def test_arguments_are_checked_before_anything_is_sent(self):
        cases = (
            ({"repo": "not a repo"}, "invalid_repo"),
            ({"role": "deploy"}, "invalid_role"),
            ({"issue": 0}, "invalid_issue"),
            ({"issue": True}, "invalid_issue"),
            ({"issue": "42"}, "invalid_issue"),
            ({"role": "plan", "pull": 5}, "invalid_pull"),
            ({"role": "implement", "pull": 5}, "invalid_pull"),
            ({"role": "review", "pull": 0}, "invalid_pull"),
            ({"role": "review", "pull": False}, "invalid_pull"),
        )
        for overrides, reason in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(self.dispatch(**overrides).structured, {"error": reason})
        with self.assertRaisesRegex(github_actions.DispatchRefused, "repo_not_allowed"):
            self.dispatch(repo="gdsanger/Other")
        self.assertEqual(self.sent, [])
        self.conn.secret_encrypted = ""
        with self.assertRaisesRegex(github_actions.DispatchRefused, "config_invalid"):
            self.dispatch()
        self.assertEqual(self.sent, [])

    def test_connection_for_needs_exactly_one_enabled_connection_naming_the_repo(self):
        self.assertEqual(github_actions.connection_for(REPO.lower()), self.conn)
        self.assertIsNone(github_actions.connection_for("gdsanger/Other"))
        twin = Connection.objects.create(
            name="Twin", slug="twin", kind=Connection.Kind.GITHUB_ACTIONS, config={"repo": REPO}
        )
        self.assertIsNone(github_actions.connection_for(REPO))
        twin.enabled = False
        twin.save(update_fields=["enabled"])
        self.assertEqual(github_actions.connection_for(REPO), self.conn)
        Connection.objects.create(
            name="Issues",
            slug="issues",
            kind=Connection.Kind.GITHUB_ISSUES,
            config={"repo": "gdsanger/Third", "repos": ["gdsanger/Third"]},
        )
        self.assertIsNone(github_actions.connection_for("gdsanger/Third"))

    @override_settings(JEEVES_IMPROVEMENT_GITHUB_REPO="gdsanger/Other")
    def test_old_approval_cannot_dispatch_after_destination_changes(self):
        with self.assertRaisesRegex(github_actions.DispatchRefused, "repo_not_allowed"):
            self.dispatch()
        self.assertEqual(self.sent, [])

    def test_connections_page_can_sync_and_list_the_agent_tool(self):
        self.client.force_login(self.user)
        sync_url = reverse("web:connection_tools", args=[self.conn.pk])
        self.assertContains(self.client.get(reverse("web:connections")), sync_url)
        response = self.client.post(sync_url, follow=True)
        self.assertContains(response, "dispatch_agent")
        self.assertTrue(
            self.conn.tools.filter(name=github_actions.TOOL, classification="unclassified").exists()
        )
