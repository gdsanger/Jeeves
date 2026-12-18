"""A conversation on a matter is analysed; its points become todos or support cases only by a
click, each at most once (ADR 0103)."""

from __future__ import annotations

import tempfile
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from jeeves.audit.models import AuditEntry
from jeeves.context import service as context
from jeeves.context.models import MatterItem
from jeeves.orchestration import matter_points, matters
from jeeves.orchestration.models import ResultTake, SupportCase, Task, Todo
from jeeves.orchestration.test_matters import Base, envelope
from jeeves.skills.definition import load
from jeeves.skills.models import SkillRun
from jeeves.storage import service as storage

VTT = b"""WEBVTT

00:00:01.000 --> 00:00:04.000
<v Christian Angermeier>Wie geht es mit dem Export?</v>

00:00:05.000 --> 00:00:09.000
<v Anna Muster>Der Export bricht seit Montag ab. Ich schicke dir bis Freitag die Liste.</v>
"""

RESULT = {
    "summary": "Ihr habt über den **Export** gesprochen.",
    "agreements": ["Anna schickt die Liste."],
    "todos": [
        {
            "title": "Liste an Christian schicken",
            "detail": "Offene Exporte.",
            "owner": "Anna Muster",
            "due": "bis Freitag",
        },
        {"title": "Schulung buchen", "detail": "", "owner": "du", "due": ""},
        {"title": "", "detail": "ohne Titel fällt weg", "owner": "", "due": ""},
    ],
    "problems": [{"title": "Export bricht ab", "detail": "Seit Montag, betrifft Anna."}],
    "open_points": ["Wer prüft den Export?"],
}


@mock.patch("jeeves.orchestration.service.async_task")
class ConversationTests(Base):
    def setUp(self):
        super().setUp()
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
        self.matter = matters.create("Mitarbeiter Anna", by_user=self.user)
        self.transcript = self.store("Besprechung Anna.vtt", VTT, "text/vtt")
        matters.attach(self.matter, str(self.transcript.urn), by_user=self.user)

    def tearDown(self):
        self.media.disable()
        self.tmp.cleanup()

    def store(self, name, content, content_type):
        upload, _ = storage.store(
            SimpleUploadedFile(name, content, content_type), uploaded_by=self.user
        )
        context.index_upload(upload, embed=False)
        return upload

    def analysed(self):
        from jeeves.agents.tests import SequenceProvider
        from jeeves.ai.providers import override_provider
        from jeeves.skills import runner

        task = matters.start_skill(self.matter, "matter-conversation", by_user=self.user)
        provider = SequenceProvider([envelope(RESULT, title="Gespräch: Besprechung Anna")])
        with override_provider("anthropic", provider):
            run = runner.run_skill(
                "matter-conversation", task.inputs, on_behalf_of=self.user, task_urn=str(task.urn)
            )
        Task.objects.filter(pk=task.pk).update(status=Task.Status.DONE)
        return run, provider.requests[0].messages[0].content

    def test_skill_reads_the_whole_transcript_in_its_own_section(self, _async):
        skill = load("matter-conversation")
        self.assertEqual(skill.category, "C")
        self.assertEqual(skill.actions, ())
        inputs = matters.skill_inputs(self.matter, skill)
        self.assertEqual(inputs["upload_urn"], str(self.transcript.urn))
        self.assertEqual(inputs["filename"], "Besprechung Anna.vtt")
        run, message = self.analysed()
        self.assertEqual(run.status, SkillRun.Status.OK)
        self.assertIn('<file name="Besprechung Anna.vtt">', message)
        self.assertIn("[00:05] Anna Muster: Der Export bricht seit Montag ab.", message)
        self.assertNotIn("-->", message)
        self.assertIn("(Steht oben in einem eigenen Abschnitt.)", message)  # not twice

    def test_file_must_belong_to_the_matter(self, _async):
        other = self.store("fremd.txt", b"Anderes Thema", "text/plain")
        skill = load("matter-conversation")
        with self.assertRaises(matters.MatterError) as foreign:
            matters.skill_inputs(self.matter, skill, upload_urn=str(other.urn))
        self.assertEqual(foreign.exception.reason, "file")
        empty = matters.create("Leer", by_user=self.user)
        with self.assertRaises(matters.MatterError) as none:
            matters.start_skill(empty, "matter-conversation", by_user=self.user)
        self.assertEqual(none.exception.reason, "no_file")

    def test_todos_only_by_click_and_only_once(self, _async):
        run, _ = self.analysed()
        self.assertFalse(Todo.objects.exists())  # nothing before the click
        (row,) = matter_points.annotate(self.matter, matters.results(self.matter))
        self.assertEqual(
            [p["title"] for p in row["todos"]], ["Liste an Christian schicken", "Schulung buchen"]
        )
        self.assertEqual(row["agreements"], ["Anna schickt die Liste."])
        self.assertEqual(row["todos_open"], 2)

        (todo,) = matter_points.take_todos(self.matter, run.pk, [0], by_user=self.user)
        self.assertTrue(todo.text.startswith("Liste an Christian schicken\n\nOffene Exporte."))
        self.assertIn("Wer: Anna Muster · Bis: bis Freitag", todo.text)
        self.assertIn(f"({run.urn}), Punkt 1", todo.text)
        self.assertTrue(
            self.matter.items.filter(urn=str(todo.urn), state=MatterItem.State.ATTACHED).exists()
        )
        again = matter_points.take_todos(self.matter, run.pk, None, by_user=self.user)
        self.assertEqual([t.title for t in again], ["Schulung buchen"])
        self.assertEqual(matter_points.take_todos(self.matter, run.pk, None, by_user=self.user), [])
        self.assertEqual(Todo.objects.count(), 2)
        (row,) = matter_points.annotate(self.matter, matters.results(self.matter))
        self.assertEqual(row["todos_open"], 0)
        self.assertEqual(row["todos"][0]["target"], str(todo.urn))
        self.assertTrue(
            AuditEntry.objects.filter(action="orchestration.matter_points_taken").exists()
        )
        with self.assertRaises(matter_points.PointError):
            matter_points.take_todos(self.matter, run.pk, [7], by_user=self.user)

    @override_settings(JEEVES_SUPPORT_SKILL="support-case")
    def test_problem_becomes_a_support_case_with_the_transcript(self, _async):
        run, _ = self.analysed()
        case = matter_points.take_problem(self.matter, run.pk, 0, by_user=self.user)
        self.assertEqual(case.matter_urn, str(self.matter.urn))
        self.assertEqual(case.upload_urns, [str(self.transcript.urn)])
        self.assertTrue(case.request_text.startswith("Export bricht ab\n\nSeit Montag"))
        with self.assertRaises(matter_points.PointError) as twice:
            matter_points.take_problem(self.matter, run.pk, 0, by_user=self.user)
        self.assertEqual(twice.exception.reason, "taken")
        self.assertEqual(SupportCase.objects.count(), 1)

    def test_run_of_another_matter_is_refused(self, _async):
        run, _ = self.analysed()
        other = matters.create("Anderes", by_user=self.user)
        with self.assertRaises(matter_points.PointError) as foreign:
            matter_points.take_todos(other, run.pk, None, by_user=self.user)
        self.assertEqual(foreign.exception.reason, "run")
        SkillRun.objects.filter(pk=run.pk).update(status=SkillRun.Status.UNCLEAR)
        with self.assertRaises(matter_points.PointError):
            matter_points.take_todos(self.matter, run.pk, None, by_user=self.user)
        self.assertFalse(ResultTake.objects.exists())

    def test_page_offers_the_points_and_takes_them(self, _async):
        run, _ = self.analysed()
        self.client.force_login(self.user)
        url = reverse("web:matter", args=[self.matter.pk])
        page = self.client.get(url)
        self.assertContains(page, "Gespräch auswerten")
        self.assertContains(page, "Aufgaben daraus")
        self.assertContains(page, "Liste an Christian schicken")
        self.assertContains(page, "Als Support-Fall ausarbeiten")
        action = reverse("web:matter_action", args=[self.matter.pk, "punkte"])
        response = self.client.post(action, {"lauf": run.pk, "alle": "1"}, follow=True)
        self.assertContains(response, "2 Aufgaben angelegt")
        self.assertContains(response, "übernommen")
        self.assertEqual(Todo.objects.count(), 2)
