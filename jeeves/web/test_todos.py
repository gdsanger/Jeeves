import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.orchestration.models import Task, Todo


class TodoPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        patcher = mock.patch("jeeves.orchestration.service.async_task")
        patcher.start()
        self.addCleanup(patcher.stop)

    def capture(self, text="Kalle: TCC-Export hakt", **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("web:todo_capture"), {"text": text, **extra})

    def test_capture_from_the_page_and_from_home(self):
        response = self.capture()
        self.assertRedirects(response, reverse("web:todos"))
        self.assertRedirects(self.capture("Zweite", next="home"), reverse("web:home"))
        self.assertEqual(Todo.objects.filter(on_behalf_of=self.user).count(), 2)
        self.assertTrue(Task.objects.filter(followup="qualify_todo").exists())
        page = self.client.get(reverse("web:todos"))
        self.assertContains(page, "Kalle: TCC-Export hakt")
        self.assertContains(page, "autofocus")

    def test_empty_capture_is_an_error_not_a_crash(self):
        response = self.client.post(reverse("web:todo_capture"), {"text": "   "}, follow=True)
        self.assertContains(response, "leer")
        self.assertFalse(Todo.objects.exists())

    def test_share_target_prefills_without_saving(self):
        response = self.client.get(
            reverse("web:todos"),
            {"title": "Artikel", "text": "Lesenswert", "url": "https://example.org/a"},
        )
        self.assertContains(response, "Artikel\nLesenswert\nhttps://example.org/a")
        self.assertFalse(Todo.objects.exists())

    def test_edit_done_and_reopen(self):
        self.capture()
        todo = Todo.objects.get()
        response = self.client.post(
            reverse("web:todo", args=[todo.pk]),
            {
                "title": "TCC-Export prüfen",
                "description": "",
                "priority": 2,
                "due_on": "2026-12-20",
                "product": "TradingControlCenter",
            },
        )
        self.assertRedirects(response, reverse("web:todo", args=[todo.pk]))
        todo.refresh_from_db()
        self.assertEqual((todo.title, todo.priority), ("TCC-Export prüfen", 2))
        self.assertIsNotNone(todo.edited_at)
        self.client.post(reverse("web:todo_action", args=[todo.pk, "erledigt"]))
        todo.refresh_from_db()
        self.assertEqual(todo.status, Todo.Status.DONE)
        self.client.post(reverse("web:todo_action", args=[todo.pk, "oeffnen"]))
        todo.refresh_from_db()
        self.assertEqual(todo.status, Todo.Status.OPEN)
        self.assertEqual(
            self.client.post(reverse("web:todo_action", args=[todo.pk, "loeschen"])).status_code,
            404,
        )

    def test_invalid_edit_shows_errors(self):
        self.capture()
        todo = Todo.objects.get()
        response = self.client.post(
            reverse("web:todo", args=[todo.pk]),
            {"title": "", "priority": 9, "due_on": "morgen"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "msg error")

    def test_todos_of_others_are_404(self):
        other = get_user_model().objects.create_user("fremd")
        todo = Todo.objects.create(text="x", title="x", on_behalf_of=other)
        self.assertEqual(self.client.get(reverse("web:todo", args=[todo.pk])).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("web:todo_action", args=[todo.pk, "erledigt"])).status_code,
            404,
        )

    def test_login_required(self):
        self.client.logout()
        response = self.client.get(reverse("web:todos"), {"text": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("text%3Dx", response["Location"])

    def test_manifest_has_shortcut_and_share_target(self):
        self.client.logout()
        response = self.client.get(reverse("web:manifest"))
        self.assertEqual(response["Content-Type"], "application/manifest+json")
        data = json.loads(response.content)
        self.assertEqual(data["share_target"]["action"], reverse("web:capture"))
        self.assertEqual(data["shortcuts"][0]["url"], reverse("web:capture"))
        self.assertEqual(data["display"], "standalone")
