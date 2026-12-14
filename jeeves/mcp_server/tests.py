import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from mcp.client._memory import InMemoryTransport
from oauth2_provider.models import get_access_token_model, get_application_model
from starlette.testclient import TestClient

from jeeves.connections.mcp_client import McpClient
from jeeves.orchestration.models import Task
from jeeves.skills.models import SkillDraft
from jeeves.skills.tests import write_skill

from . import oauth, server, tools

Application = get_application_model()
AccessToken = get_access_token_model()
CLAUDE = "https://claude.ai/api/mcp/auth_callback"

SKILL_MD = "---\nname: notiz\ndescription: Kurze Notiz anlegen.\n---\nSchreibe eine Notiz.\n"


def make_token(user, token="tok", **kw):
    app = Application.objects.create(
        name="Claude",
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=CLAUDE,
    )
    values = {
        "user": user,
        "application": app,
        "token": token,
        "expires": timezone.now() + timedelta(hours=1),
        "scope": "jeeves",
        **kw,
    }
    return AccessToken.objects.create(**values)


class RedirectUriTests(TestCase):
    def check(self, body):
        request = RequestFactory().post("/oauth/register/", body, content_type="application/json")
        return oauth.AllowedRedirectUris().has_permission(request)

    def test_only_allow_listed_redirect_uris_may_register(self):
        self.assertTrue(self.check({"redirect_uris": [CLAUDE]}))
        self.assertFalse(self.check({"redirect_uris": [CLAUDE, "https://evil.example/cb"]}))
        self.assertFalse(self.check({"redirect_uris": []}))
        self.assertFalse(self.check("kaputt"))


class TokenTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian")

    def test_valid_token_carries_the_user(self):
        make_token(self.user)
        self.assertEqual(oauth.check_token("tok").subject, str(self.user.pk))

    def test_invalid_tokens_are_refused(self):
        make_token(self.user, token="old", expires=timezone.now() - timedelta(seconds=1))
        make_token(self.user, token="scope", scope="read")
        make_token(self.user, token="other", resource=["https://anderer.example/mcp"])
        for token in ("old", "scope", "other", "unknown"):
            self.assertIsNone(oauth.check_token(token), token)
        make_token(self.user, token="inactive")
        self.user.is_active = False
        self.user.save()
        self.assertIsNone(oauth.check_token("inactive"))


class SkillDirs:
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.local = Path(self.tmp.name) / "local"
        self.repo.mkdir()
        self.dirs = override_settings(
            JEEVES_SKILLS_DIR=str(self.repo), JEEVES_LOCAL_SKILLS_DIR=str(self.local)
        )
        self.dirs.enable()
        write_skill(self.repo)  # "triage"
        self.user = get_user_model().objects.create_user("christian")

    def tearDown(self):
        self.dirs.disable()
        self.tmp.cleanup()
        super().tearDown()

    def yaml(self):
        return (self.repo / "triage" / "jeeves.yaml").read_text()


class ToolFunctionTests(SkillDirs, TestCase):
    def test_skill_drafts_never_touch_repository_skills(self):
        with self.assertRaises(tools.ToolError):
            tools.save_skill_draft(self.user, "triage", SKILL_MD, self.yaml())
        self.assertFalse(SkillDraft.objects.exists())

    def test_draft_is_saved_but_not_active(self):
        result = tools.save_skill_draft(
            self.user, "notiz", SKILL_MD.replace("notiz", "notiz"), self.yaml()
        )
        self.assertIn("draft_id", result)
        self.assertNotIn("notiz", [s["name"] for s in tools.list_skills(self.user)])

    def test_list_skills_marks_disabled_skills(self):
        with override_settings(JEEVES_SKILLS_DISABLED=["triage"]):
            listed = {e["name"]: e for e in tools.list_skills(self.user)}
        self.assertTrue(listed["triage"]["disabled"])
        self.assertNotIn("category", listed["triage"])

    def test_lint_skill_reports_problems(self):
        self.assertFalse(tools.lint_skill(self.user, "notiz", "kein frontmatter", "x: 1")["valid"])

    def test_start_task_only_for_known_skills(self):
        with self.assertRaises(tools.ToolError):
            tools.start_task(self.user, "skill", "gibt-es-nicht", {})
        with mock.patch("jeeves.orchestration.service.async_task"):
            result = tools.start_task(self.user, "skill", "triage", {"text": "x"})
        task = Task.objects.get(pk=result["task_id"])
        self.assertEqual((task.origin, task.on_behalf_of), (Task.Origin.USER, self.user))
        self.assertEqual(tools.get_task(self.user, task.pk)["status"], task.status)

    def test_tasks_of_others_are_invisible(self):
        other = get_user_model().objects.create_user("fremd")
        with mock.patch("jeeves.orchestration.service.async_task"):
            result = tools.start_task(other, "skill", "triage", {"text": "x"})
        with self.assertRaises(tools.ToolError):
            tools.get_task(self.user, result["task_id"])

    def test_capture_and_list_todos(self):
        with mock.patch("jeeves.orchestration.service.async_task"):
            result = tools.capture_todo(self.user, "Kalle: TCC-Export hakt")
        self.assertTrue(result["url"].endswith(f"/aufgaben/{result['todo_id']}/"))
        listed = tools.list_open_todos(self.user)
        self.assertEqual([t["title"] for t in listed], ["Kalle: TCC-Export hakt"])
        other = get_user_model().objects.create_user("fremd")
        self.assertEqual(tools.list_open_todos(other), [])
        with self.assertRaises(tools.ToolError):
            tools.capture_todo(self.user, " ")

    def test_nothing_can_approve_or_change_rules_through_mcp(self):
        names = {t.name for t in tools.REGISTRY}
        for forbidden in ("approve", "reject", "accept", "rule", "pause", "autonomy", "classify"):
            self.assertFalse([n for n in names if forbidden in n], forbidden)


class ServerTests(SkillDirs, TestCase):
    """Tool listing and calls through the MCP SDK, in memory and in the test's thread."""

    def mcp(self):
        return McpClient(lambda: InMemoryTransport(server.build_server()))

    def test_tools_are_listed_with_read_only_hints(self):
        specs = {s.name: s for s in self.mcp().list_tools()}
        self.assertIn("search_context", specs)
        self.assertNotIn("user", specs["start_task"].input_schema.get("properties", {}))

    def call(self, tool_name, **arguments):
        """The synchronous part of a call (user lookup, tool, error mapping) in this thread.
        The async wrapper only adds the token check, tested without a database below."""
        definition = next(d for d in tools.REGISTRY if d.name == tool_name)
        with mock.patch.object(server, "close_old_connections"):
            value, error = server._execute(definition, str(self.user.pk), arguments)
        return server._error(error) if error else server._result(value)

    def test_call_runs_as_the_token_user(self):
        result = self.call("list_skills")
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(json.loads(result.content[0].text)[0]["name"], "triage")

    def test_call_without_token_is_refused(self):
        with mock.patch.object(server, "get_access_token", return_value=None):
            result = self.mcp().call_tool("list_skills", {})
        self.assertTrue(result.is_error)
        self.assertIn("Nicht angemeldet", result.texts[0])

    def test_tool_errors_come_back_as_errors(self):
        result = self.call("get_skill", name="gibt-es-nicht")
        self.assertTrue(result.is_error)
        self.assertIn("Hinweis", result.content[0].text)

    def test_unexpected_errors_do_not_leak(self):
        with mock.patch.object(tools, "valid_skills", side_effect=RuntimeError("geheim")):
            result = self.call("list_skills")
        self.assertTrue(result.is_error)
        self.assertNotIn("geheim", result.content[0].text)


@override_settings(ALLOWED_HOSTS=["testserver"])
class HttpTests(TestCase):
    """The ASGI split and the OAuth protection over HTTP."""

    def setUp(self):
        from config.asgi import build_application

        self.http = TestClient(build_application(server.build_app()))
        self.http.__enter__()
        self.addCleanup(self.http.__exit__, None, None, None)

    def test_mcp_without_token_is_401_and_points_to_metadata(self):
        response = self.http.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        self.assertEqual(response.status_code, 401)
        self.assertIn("oauth-protected-resource/mcp", response.headers["www-authenticate"])

    def test_resource_and_server_metadata(self):
        from django.conf import settings

        resource = self.http.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], settings.MCP_RESOURCE_URL)
        server_meta = self.http.get("/.well-known/oauth-authorization-server").json()
        self.assertIn("registration_endpoint", server_meta)
        self.assertIn("S256", server_meta["code_challenge_methods_supported"])
