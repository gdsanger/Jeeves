"""A case Christian starts himself, without a mail, file or todo (ADR 0110)."""

from __future__ import annotations

import tempfile
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from jsonschema import Draft202012Validator

from jeeves.agents.definition import load as load_agent
from jeeves.agents.models import AgentRun
from jeeves.orchestration import casework
from jeeves.orchestration.models import CaseBrief, Event, Task
from jeeves.orchestration.service import JOB_INDEX_UPLOAD, OfferError
from jeeves.skills import web_sources
from jeeves.storage.models import Upload

KEY = Fernet.generate_key().decode()


@override_settings(JEEVES_ENCRYPTION_KEYS=[KEY])
@mock.patch("jeeves.orchestration.service.async_task")
class CaseBriefTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.tmp = tempfile.TemporaryDirectory()
        self.media = override_settings(
            STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": self.tmp.name},
                },
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
            }
        )
        self.media.enable()
        self.client.force_login(self.user)

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def file(self, name="rechnung.txt", content=b"Rechnung Shapr3D"):
        return SimpleUploadedFile(name, content, "text/plain")

    def test_brief_starts_the_case_worker_with_inputs_built_by_code(self, _async):
        with self.captureOnCommitCallbacks(execute=True):
            brief, refused = casework.start_brief(
                "Prüf, ob Shapr3D das Jahresabo erstattet.\nDetails siehe Rechnung.",
                by_user=self.user,
                files=[self.file()],
                contexts=["privat", "privat", " "],
            )
        self.assertEqual(refused, [])
        self.assertEqual(brief.title, "Prüf, ob Shapr3D das Jahresabo erstattet.")
        self.assertEqual(brief.contexts, ["privat"])
        task = Task.objects.get()
        self.assertEqual((task.kind, task.name), (Task.Kind.AGENT, casework.CASE_AGENT))
        self.assertEqual((task.origin, task.origin_urn), (Task.Origin.USER, str(brief.urn)))
        self.assertEqual(task.contexts, ["privat"])
        self.assertEqual(brief.task_urn, str(task.urn))
        upload = Upload.objects.get()
        self.assertEqual(
            task.inputs,
            {
                "subject_urn": f"jeeves:case:{brief.pk}",
                "case_urn": f"jeeves:case:{brief.pk}",
                "title": brief.title,
                "text": brief.text,
                "attachments": [{"urn": str(upload.urn), "name": "rechnung.txt"}],
                "contexts": ["privat"],
            },
        )
        Draft202012Validator(load_agent(casework.CASE_AGENT).input_schema).validate(task.inputs)
        indexed = [c.args[1] for c in _async.call_args_list if c.args[0] == JOB_INDEX_UPLOAD]
        self.assertEqual(indexed, [upload.pk])
        event = Event.objects.get(type="upload.received")
        self.assertEqual(event.payload["case"], str(brief.urn))

    def test_empty_or_too_long_brief_is_refused(self, _async):
        with self.assertRaises(OfferError) as empty:
            casework.start_brief("   ", by_user=self.user)
        self.assertEqual(empty.exception.reason, "empty")
        with self.assertRaises(OfferError) as long:
            casework.start_brief("x" * 4001, by_user=self.user)
        self.assertEqual(long.exception.reason, "too_long")
        self.assertFalse(CaseBrief.objects.exists())
        self.assertFalse(Task.objects.exists())

    def test_long_first_line_is_cut_for_the_title(self, _async):
        brief, _ = casework.start_brief("Wort " * 40, by_user=self.user)
        self.assertTrue(brief.title.endswith(" …"))
        self.assertLessEqual(len(brief.title), 82)

    def test_urls_in_the_brief_count_as_given_by_the_person(self, _async):
        brief, _ = casework.start_brief(
            "Lies https://vendor.example/refund und sag mir, was gilt.", by_user=self.user
        )
        conf = web_sources.research_settings(Task.objects.get().inputs)
        self.assertEqual(conf["urls"], ["https://vendor.example/refund"])
        # In a mail case the same text would be the mail's, never the person's.
        conf = web_sources.research_settings(
            {"subject_urn": "jeeves:mail:1", "text": "https://phish.example/"}
        )
        self.assertEqual(conf["urls"], [])

    def test_modal_on_the_dashboard_and_the_pages(self, _async):
        home = self.client.get(reverse("web:home"))
        self.assertContains(home, 'popovertarget="neuer-fall-dialog"')
        self.assertContains(home, 'id="neuer-fall-dialog"')
        response = self.client.post(
            reverse("web:cases"),
            {"text": "Was kostet ein Upgrade?", "contexts": "privat", "files": [self.file()]},
        )
        brief = CaseBrief.objects.get()
        self.assertRedirects(response, reverse("web:case", args=[brief.pk]))
        page = self.client.get(reverse("web:case", args=[brief.pk]))
        self.assertContains(page, "Was kostet ein Upgrade?")
        self.assertContains(page, "rechnung.txt")
        listing = self.client.get(reverse("web:cases"))
        self.assertContains(listing, "Was kostet ein Upgrade?")

    def test_case_file_shows_once_the_run_exists(self, _async):
        brief, _ = casework.start_brief("Prüf etwas.", by_user=self.user)
        task = Task.objects.get()
        run = AgentRun.objects.create(
            agent=casework.CASE_AGENT,
            inputs=task.inputs,
            task_urn=str(task.urn),
            on_behalf_of=self.user,
            summary="Erstattung binnen 14 Tagen.",
        )
        task.run_urn = str(run.urn)
        task.save(update_fields=["run_urn"])
        page = self.client.get(reverse("web:case", args=[brief.pk]))
        self.assertContains(page, "Fallakte")
        self.assertContains(page, "Erstattung binnen 14 Tagen.")

    def test_empty_post_is_a_form_error(self, _async):
        response = self.client.post(reverse("web:cases"), {"text": ""})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CaseBrief.objects.exists())

    def test_foreign_case_is_404(self, _async):
        other = get_user_model().objects.create_user("other")
        brief, _ = casework.start_brief("Fremd.", by_user=other)
        self.assertEqual(self.client.get(reverse("web:case", args=[brief.pk])).status_code, 404)
