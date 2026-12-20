"""Quick capture: one entry, one item per capture id, inferred values only proposed (ADR 0124)."""

import json
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.context.models import Matter, MatterItem
from jeeves.orchestration import capture
from jeeves.orchestration.models import Capture, Todo
from jeeves.storage.models import Upload

from .test_mail import MailBase


def photo(name="foto.jpg", data=b"\xff\xd8\xff\xe0 jpeg"):
    return SimpleUploadedFile(name, data, content_type="image/jpeg")


class InferTests(SimpleTestCase):
    def test_dates_and_people_are_proposed_by_code(self):
        monday = date(2026, 12, 21)
        self.assertEqual(
            capture.infer("morgen Anna anrufen", today=monday)["due_on"], date(2026, 12, 22)
        )
        self.assertEqual(capture.infer("bis Freitag", today=monday)["due_on"], date(2026, 12, 25))
        self.assertEqual(capture.infer("am Montag", today=monday)["due_on"], date(2026, 12, 28))
        self.assertEqual(capture.infer("bis 5.1.", today=monday)["due_on"], date(2027, 1, 5))
        self.assertIsNone(capture.infer("Milch kaufen", today=monday)["due_on"])
        found = capture.infer("Termin mit Anna Maier, Rückruf an @Bernd", today=monday)
        self.assertEqual(found["people"], ["Anna Maier", "Bernd"])


class SubmitTests(MailBase):
    def submit(self, **kw):
        values = {"by_user": self.user, "kind": "todo", "text": "Angebot schicken"}
        values.update(kw)
        return capture.submit(kw.pop("capture_id", None) or capture.new_id(), **values)

    def test_retry_with_the_same_id_creates_one_item(self):
        key = capture.new_id()
        first, created = capture.submit(key, by_user=self.user, kind="todo", text="Anrufen")
        again, created_again = capture.submit(key, by_user=self.user, kind="todo", text="Anrufen")
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(Todo.objects.count(), 1)
        self.assertEqual(first.result_urn, str(Todo.objects.get().urn))
        self.assertTrue(
            AuditEntry.objects.filter(action="orchestration.capture_submitted").exists()
        )

    def test_task_with_photo_link_date_and_people(self):
        cap, _ = self.submit(
            text="Zählerstand",
            link="https://example.org/x",
            files=[photo()],
            due_on=date(2027, 1, 2),
            people="Anna, anna, Bernd",
        )
        todo = Todo.objects.get()
        self.assertIn("Link: https://example.org/x", todo.text)
        self.assertIn("Wer: Anna, Bernd", todo.text)
        self.assertIn("Dateien: foto.jpg", todo.text)
        self.assertEqual(todo.due_on, date(2027, 1, 2))
        self.assertEqual(cap.files, 1)
        self.assertEqual(Upload.objects.count(), 1)

    def test_note_is_stored_as_text_in_the_context(self):
        cap, _ = self.submit(kind="note", text="Idee: Blog über Tagesplan")
        upload = Upload.objects.get()
        self.assertEqual(cap.result_urn, str(upload.urn))
        self.assertTrue(upload.original_name.endswith(".md"))
        self.assertFalse(Todo.objects.exists())
        files_only, _ = self.submit(kind="note", text="", files=[photo("b.jpg", b"\xff\xd8 b")])
        self.assertEqual(Upload.objects.count(), 2)
        self.assertTrue(files_only.result_urn.startswith("jeeves:upload:"))

    def test_matter_new_or_existing_gets_files_and_note(self):
        cap, _ = self.submit(
            kind="matter", matter_title="Dach", text="Angebot Dachdecker", files=[photo()]
        )
        matter = Matter.objects.get(title="Dach")
        self.assertEqual(cap.result_urn, str(matter.urn))
        self.assertEqual(matter.items.filter(state=MatterItem.State.ATTACHED).count(), 2)
        with self.assertRaises(capture.CaptureError):
            self.submit(kind="matter", text="x")

    def test_empty_task_and_bad_id_are_refused(self):
        with self.assertRaises(capture.CaptureError) as caught:
            self.submit(text="  ")
        self.assertEqual(caught.exception.reason, "empty")
        with self.assertRaises(capture.CaptureError):
            capture.submit("nope", by_user=self.user, kind="todo", text="x")
        self.assertFalse(Capture.objects.exists())


class PageTests(MailBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_one_hand_flow_and_retry(self):
        page = self.client.get(reverse("web:capture"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "autofocus")
        key = page.context["form"].initial["capture_id"]
        data = {"capture_id": key, "kind": "todo", "text": "Morgen Anna anrufen"}
        first = self.client.post(reverse("web:capture"), data)
        self.assertEqual(first.status_code, 302)
        retry = self.client.post(reverse("web:capture"), data)
        self.assertEqual(retry.status_code, 302)
        self.assertEqual(Todo.objects.count(), 1)

    def test_share_of_text_prefills_and_proposes(self):
        page = self.client.get(
            reverse("web:capture"),
            {"title": "Artikel", "text": "morgen lesen", "url": "https://example.org"},
        )
        initial = page.context["form"].initial
        self.assertIn("Artikel", initial["text"])
        self.assertEqual(initial["link"], "https://example.org")
        self.assertIsNotNone(initial["due_on"])
        self.assertFalse(Todo.objects.exists())

    def test_preview_returns_review_fields(self):
        response = self.client.post(reverse("web:capture_preview"), {"text": "mit Anna morgen"})
        self.assertContains(response, 'value="Anna"')

    def test_file_share_only_when_switched_on(self):
        manifest = json.loads(self.client.get(reverse("web:manifest")).content)
        self.assertEqual(manifest["share_target"]["method"], "GET")
        self.assertEqual(manifest["share_target"]["action"], reverse("web:capture"))
        response = self.client.post(reverse("web:capture_share"), {"files": photo()})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Upload.objects.exists())
        with override_settings(JEEVES_SHARE_FILES=True):
            manifest = json.loads(self.client.get(reverse("web:manifest")).content)
            self.assertEqual(manifest["share_target"]["method"], "POST")
            response = self.client.post(
                reverse("web:capture_share"), {"files": photo(), "text": "Beleg"}
            )
        self.assertEqual(Upload.objects.count(), 1)
        self.assertFalse(Capture.objects.exists())
        shared = response.context["form"].initial["shared"]
        key = response.context["form"].initial["capture_id"]
        self.client.post(
            reverse("web:capture"),
            {"capture_id": key, "kind": "note", "text": "Beleg", "shared": shared},
        )
        self.assertEqual(Capture.objects.get().files, 1)

    def test_text_stays_usable_without_microphone(self):
        page = self.client.get(reverse("web:capture"))
        self.assertContains(page, '<textarea name="text"')
        self.assertNotContains(page, "getUserMedia")
