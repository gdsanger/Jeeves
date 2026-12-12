import tempfile
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from jeeves.approvals import service
from jeeves.approvals.models import Proposal
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.storage.models import Upload

ACTION = {"name": "a", "connection": "agira", "tool": "t", "arguments": {"x": 1}, "target_args": []}


class FakeClient:
    def call_tool(self, name, arguments):
        return ToolResult(is_error=False)


@override_settings(JEEVES_ENCRYPTION_KEYS=[Fernet.generate_key().decode()])
class WebTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": self.tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            },
            JEEVES_SKILLS_DIR=self.tmp.name + "/skills",
        )
        self.media.enable()
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.other = get_user_model().objects.create_user("fremd", password="pw")
        self.client.force_login(self.user)

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def proposal(self, user=None, **kw):
        return service.create(
            skill="triage",
            run_urn="jeeves:run:1",
            category="C",
            title="Issue anlegen",
            actions=[ACTION],
            on_behalf_of=user or self.user,
            **kw,
        )

    def test_login_required(self):
        self.client.logout()
        for name in ("web:home", "web:inbox", "web:studio"):
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 302)
            self.assertIn(reverse("login"), response["Location"])

    def test_login_page_renders(self):
        self.client.logout()
        self.assertContains(self.client.get(reverse("login")), "Anmelden")

    def test_home_and_inbox_show_open_proposals(self):
        p = self.proposal()
        self.assertContains(self.client.get(reverse("web:home")), "Issue anlegen")
        self.assertContains(self.client.get(reverse("web:inbox")), p.title)

    def test_foreign_proposal_is_404(self):
        p = self.proposal(user=self.other)
        self.assertEqual(self.client.get(reverse("web:proposal", args=[p.pk])).status_code, 404)

    def test_approve_with_fingerprint_executes(self):
        conn = Connection.objects.create(name="Agira", slug="agira", kind="mcp")
        sync_tools(conn, [ToolSpec("t")], on_behalf_of=self.user)
        classify_tool(Tool.objects.get(), "write", by_user=self.user)
        p = self.proposal()
        detail = self.client.get(reverse("web:proposal", args=[p.pk]))
        self.assertContains(detail, p.fingerprint)
        with mock.patch(
            "jeeves.connections.tools.McpClient.for_connection", return_value=FakeClient()
        ):
            self.client.post(
                reverse("web:proposal_approve", args=[p.pk]), {"fingerprint": p.fingerprint}
            )
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.EXECUTED)

    def test_approve_with_old_fingerprint_does_nothing(self):
        p = self.proposal()
        response = self.client.post(
            reverse("web:proposal_approve", args=[p.pk]), {"fingerprint": "alt"}, follow=True
        )
        self.assertContains(response, "geändert")
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.PENDING)

    def test_approve_needs_post(self):
        p = self.proposal()
        self.assertEqual(
            self.client.get(reverse("web:proposal_approve", args=[p.pk])).status_code, 405
        )

    def test_correct_and_reject(self):
        p = self.proposal()
        self.client.post(
            reverse("web:proposal_correct", args=[p.pk]),
            {"action_index": 0, "arguments": '{"x": 5}'},
        )
        p.refresh_from_db()
        self.assertEqual(p.actions[0]["arguments"], {"x": 5})
        response = self.client.post(
            reverse("web:proposal_correct", args=[p.pk]),
            {"action_index": 0, "arguments": "kaputt"},
            follow=True,
        )
        self.assertContains(response, "kein gültiges JSON")
        self.client.post(reverse("web:proposal_reject", args=[p.pk]))
        self.assertEqual(Proposal.objects.get().status, Proposal.Status.REJECTED)

    def test_studio_shows_raw_skill_files(self):
        folder = Path(self.tmp.name) / "skills" / "kaputt"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: kaputt\n---\n")
        response = self.client.get(reverse("web:studio"))
        self.assertContains(response, "kaputt")
        self.assertContains(response, "jeeves.yaml is missing")

    def test_upload_is_stored_once_and_downloadable_by_owner_only(self):
        def post():
            f = SimpleUploadedFile("rechnung.pdf", b"%PDF-1.4 test", "application/pdf")
            return self.client.post(reverse("web:upload"), {"file": f}, follow=True)

        self.assertContains(post(), "Datei abgelegt")
        self.assertContains(post(), "schon da")
        upload = Upload.objects.get()
        self.assertEqual(upload.original_name, "rechnung.pdf")
        self.assertNotIn("rechnung", upload.file.name)
        response = self.client.get(reverse("web:download", args=[upload.pk]))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 test")
        self.client.force_login(self.other)
        self.assertEqual(
            self.client.get(reverse("web:download", args=[upload.pk])).status_code, 404
        )

    def test_upload_with_skill_queues_a_run(self):
        folder = Path(self.tmp.name) / "skills" / "ablage"
        folder.mkdir(parents=True)
        f = SimpleUploadedFile("brief.txt", b"Hallo", "text/plain")
        with mock.patch("jeeves.web.views.async_task") as task:
            response = self.client.post(
                reverse("web:upload"),
                {"file": f, "instruction": "Bitte ablegen", "skill": "ablage"},
                follow=True,
            )
        self.assertContains(response, "läuft")
        args, kwargs = task.call_args
        self.assertEqual(args[0], "jeeves.skills.tasks.run_skill_task")
        self.assertEqual(args[2]["instruction"], "Bitte ablegen")
        self.assertIn("timeout", kwargs)

    def test_skill_without_instruction_is_refused(self):
        (Path(self.tmp.name) / "skills" / "ablage").mkdir(parents=True)
        f = SimpleUploadedFile("brief.txt", b"Hallo", "text/plain")
        with mock.patch("jeeves.web.views.async_task") as task:
            self.client.post(reverse("web:upload"), {"file": f, "skill": "ablage"})
        task.assert_not_called()
        self.assertFalse(Upload.objects.exists())

    @override_settings(JEEVES_UPLOAD_MAX_BYTES=3)
    def test_too_large_upload_is_refused(self):
        f = SimpleUploadedFile("gross.txt", b"12345", "text/plain")
        response = self.client.post(reverse("web:upload"), {"file": f}, follow=True)
        self.assertContains(response, "zu groß")
        self.assertFalse(Upload.objects.exists())
