"""Letters, uploads and structured sources as Word files (ADR 0090)."""

from __future__ import annotations

import io
import zipfile
from unittest import mock

from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from docx import Document

from jeeves.context import service as context
from jeeves.documents.models import Brand
from jeeves.orchestration import office, sources
from jeeves.orchestration.service import OfferError
from jeeves.orchestration.test_sources import Base
from jeeves.skills.definition import load as load_skill
from jeeves.skills.models import SkillRun
from jeeves.storage.service import store

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def text_of(content: bytes) -> str:
    document = Document(io.BytesIO(content))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.extend(cell.text for cell in row.cells)
    return "\n".join(parts)


@mock.patch("jeeves.orchestration.service.async_task")
class WordTests(Base):
    def setUp(self):
        super().setUp()
        self.note, _new = store(
            ContentFile(
                b"<html><head><title>Notiz</title></head><body><h2>Teil</h2><p>Hallo</p>"
                b"<script>alert(1)</script></body></html>",
                name="notiz.html",
            ),
            uploaded_by=self.user,
        )
        self.note_source = context.index_text(
            str(self.note.urn), kind="upload", title="notiz.html", text="Teil Hallo", embed=False
        )
        self.brand = Brand.objects.create(
            label="perculasoft",
            name="Beispiel GmbH",
            sender="Max Muster\nMusterweg 1\n12345 Musterstadt",
            signature="Max Muster",
        )

    def finish(self, task, skill, result):
        return SkillRun.objects.create(
            skill=skill,
            task_urn=str(task.urn),
            status=SkillRun.Status.OK,
            on_behalf_of=self.user,
            inputs=task.inputs,
            result=result,
        )

    def test_letter_as_word_in_the_senders_brand(self, _async):
        task = sources.draft_letter(self.mail_source, sender="perculasoft", by_user=self.user)
        run = self.finish(
            task,
            "source-letter",
            {
                "recipient": "DHL Paket GmbH\nSträßchensweg 10\n53113 Bonn",
                "subject": "Ihr Einlieferungsbeleg",
                "text": "Sehr geehrte Damen und Herren,\n\nanbei **nicht fett**.",
            },
        )
        filename, content = office.letter_word(self.mail_source, run.pk)
        self.assertTrue(filename.startswith("brief-") and filename.endswith(".docx"))
        text = text_of(content)
        self.assertIn("DHL Paket GmbH", text)
        self.assertIn("Max Muster · Musterweg 1 · 12345 Musterstadt", text)
        self.assertIn(office.long_date(timezone.localdate(run.started_at)), text)
        self.assertIn("anbei **nicht fett**.", text)
        self.assertEqual(Document(io.BytesIO(content)).paragraphs[-1].text, "Max Muster")

    def test_letter_without_brand_uses_neutral_look_under_the_senders_name(self, _async):
        task = sources.draft_letter(self.mail_source, sender="gds", by_user=self.user)
        run = self.finish(task, "source-letter", {"subject": "Frage", "text": "Text"})
        _name, content = office.letter_word(self.mail_source, run.pk)
        document = Document(io.BytesIO(content))
        header = "\n".join(
            cell.text
            for table in document.sections[0].first_page_header.tables
            for row in table.rows
            for cell in row.cells
        )
        self.assertIn("GDS mbH", header)

    def test_letter_of_another_source_or_skill_is_refused(self, _async):
        task = sources.draft_letter(self.mail_source, sender="privat", by_user=self.user)
        run = self.finish(task, "source-letter", {"subject": "x", "text": "y"})
        with self.assertRaises(OfferError) as refused:
            office.letter_word(self.outline_source, run.pk)
        self.assertEqual(refused.exception.reason, "no_result")
        with self.assertRaises(OfferError):
            office.structured_word(self.mail_source, run.pk, Brand.neutral())

    def test_plain_word_only_for_text_uploads(self, _async):
        self.assertTrue(sources.word_offers(self.note_source)["plain"])
        self.assertFalse(sources.word_offers(self.upload_source)["plain"])
        self.assertFalse(sources.word_offers(self.mail_source)["plain"])
        filename, content = office.upload_word(self.note_source, self.brand)
        self.assertEqual(filename, "notiz.docx")
        text = text_of(content)
        self.assertIn("Notiz", text)
        self.assertIn("Hallo", text)
        self.assertNotIn("alert", text)
        with self.assertRaises(OfferError) as refused:
            office.upload_word(self.upload_source, self.brand)
        self.assertEqual(refused.exception.reason, "not_offered")

    def test_plain_text_upload_keeps_its_text_as_written(self, _async):
        upload, _new = store(
            ContentFile("Zeile **eins**\n\nÄnderung".encode("cp1252"), name="liste.txt"),
            uploaded_by=self.user,
        )
        source = context.index_text(
            str(upload.urn), kind="upload", title="liste.txt", text="x", embed=False
        )
        _name, content = office.upload_word(source, Brand.neutral())
        self.assertIn("Zeile **eins**", text_of(content))
        self.assertIn("Änderung", text_of(content))

    def test_structure_runs_the_skill_and_code_renders_its_result(self, _async):
        self.assertTrue(sources.word_offers(self.mail_source)["structure"])
        task = sources.structure(self.mail_source, hint="Tabellen bitte", by_user=self.user)
        self.assertEqual(task.name, "structure-document")
        self.assertEqual(task.inputs["mail_urn"], str(self.mail.urn))
        self.assertEqual(task.inputs["hint"], "Tabellen bitte")
        with self.assertRaises(sources.SourceError) as running:
            sources.structure(self.mail_source, by_user=self.user)
        self.assertEqual(running.exception.reason, "running")
        run = self.finish(
            task,
            "structure-document",
            {
                "title": "Einlieferung",
                "blocks": [
                    {"type": "heading", "level": 7, "text": "Überblick"},
                    {"type": "paragraph", "text": "Mit **fett** und [Link](javascript:x)."},
                    {"type": "list", "ordered": True, "items": [{"text": "eins", "level": 3}]},
                    {"type": "table", "header": ["A", "B"], "rows": [["1"], ["=SUMME(A1)", "2"]]},
                    {"type": "unknown", "text": "weg"},
                    "kaputt",
                ],
            },
        )
        rows = sources.structured(self.mail_source)
        self.assertEqual(rows[0]["run_id"], run.pk)
        self.assertEqual(rows[0]["headings"], 1)
        _name, content = office.structured_word(self.mail_source, run.pk, self.brand)
        text = text_of(content)
        for expected in ("Einlieferung", "Überblick", "eins", "=SUMME(A1)"):
            self.assertIn(expected, text)
        self.assertNotIn("weg", text)
        with zipfile.ZipFile(io.BytesIO(content)) as package:
            rels = package.read("word/_rels/document.xml.rels").decode()
        self.assertNotIn("javascript", rels)

    def test_skill_result_blocks_are_read_tolerantly(self, _async):
        blocks = office.blocks_from_skill(
            {
                "blocks": [
                    {"type": "heading", "level": 2, "text": ""},
                    {"type": "list", "items": ["x", {"text": ""}]},
                    {"type": "table", "rows": [["a", "b"], "c"]},
                ]
            }
        )
        self.assertEqual([b["type"] for b in blocks], ["table"])
        self.assertEqual(len(blocks[0]["header"]), 2)

    def test_too_long_text_is_not_structured(self, _async):
        long_source = context.index_text(
            str(self.note.urn),
            kind="upload",
            title="notiz.html",
            text="Wort " * (sources.STRUCTURE_MAX_CHARS // 4),
            embed=False,
        )
        offers = sources.word_offers(long_source)
        self.assertFalse(offers["structure"])
        self.assertTrue(offers["too_long"])
        with self.assertRaises(sources.SourceError) as refused:
            sources.structure(long_source, by_user=self.user)
        self.assertEqual(refused.exception.reason, "too_long")

    def test_structure_skill_writes_nothing(self, _async):
        skill = load_skill("structure-document")
        self.assertEqual(skill.actions, ())
        self.assertEqual(skill.category, "A")

    def test_pages_and_downloads(self, _async):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:source", args=[str(self.note.urn)]))
        self.assertContains(page, "Als Word")
        self.assertContains(page, reverse("web:source_word", args=[str(self.note.urn)]))
        download = self.client.get(
            reverse("web:source_word", args=[str(self.note.urn)]), {"marke": "perculasoft"}
        )
        self.assertEqual(download["Content-Type"], DOCX)
        refused = self.client.get(reverse("web:source_word", args=[str(self.upload.urn)]))
        self.assertRedirects(
            refused,
            reverse("web:source", args=[str(self.upload.urn)]),
            fetch_redirect_response=False,
        )
        posted = self.client.post(
            reverse("web:source_action", args=[str(self.mail.urn), "gliedern"]),
            {"structure-hint": "kurz"},
        )
        self.assertEqual(posted.status_code, 302)
        task = sources.Task.objects.get(name="structure-document")
        run = self.finish(task, "structure-document", {"title": "T", "blocks": []})
        letter_task = sources.draft_letter(self.mail_source, sender="privat", by_user=self.user)
        letter = self.finish(letter_task, "source-letter", {"subject": "S", "text": "T"})
        page = self.client.get(reverse("web:source", args=[str(self.mail.urn)]))
        self.assertContains(page, "Gegliedert für Word")
        structured_url = reverse("web:source_structured_word", args=[str(self.mail.urn), run.pk])
        letter_url = reverse("web:source_letter_word", args=[str(self.mail.urn), letter.pk])
        self.assertContains(page, structured_url)
        self.assertContains(page, letter_url)
        response = self.client.get(structured_url, {"marke": "perculasoft"})
        self.assertEqual(response["Content-Type"], DOCX)
        self.assertEqual(self.client.get(letter_url)["Content-Type"], DOCX)
        self.assertEqual(
            self.client.get(
                reverse("web:source_letter_word", args=["jeeves:mail:999", letter.pk])
            ).status_code,
            404,
        )
        self.client.logout()
        self.assertEqual(self.client.get(letter_url).status_code, 302)
