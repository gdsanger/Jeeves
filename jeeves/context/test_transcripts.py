"""Meeting transcripts (.vtt) and Word files (.docx) are read by code (ADR 0103)."""

from __future__ import annotations

import io
import zipfile
from unittest import mock

from django.test import SimpleTestCase

from jeeves.context import transcripts
from jeeves.context.extraction import ExtractionError, extract, readable_by_code

VTT = """WEBVTT

NOTE Erzeugt von Teams

a1b2/12-0
00:00:03.120 --> 00:00:05.840
<v Christian Angermeier>Hallo Anna, schön dass du da bist.</v>

a1b2/13-0
00:00:06.000 --> 00:00:08.000
<v Christian Angermeier>Wie läuft das Projekt?</v>

a1b2/14-0
00:00:09.100 --> 00:00:12.400
<v Anna Muster>Gut, aber der Export &amp; Import
hängt seit Montag.</v>

00:01:02.000 --> 00:01:04.000
<v Christian Angermeier><c.loud>Dann</c> machen wir ein Ticket.</v>

01:00:00.000 --> 01:00:01.000
<v Anna Muster>Danke.</v>
"""


def docx_bytes() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Mitarbeitergespräch", level=1)
    document.add_paragraph("Ziele für 2027 besprochen.")
    document.add_paragraph("Schulung buchen", style="List Bullet")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Thema"
    table.cell(0, 1).text = "Ergebnis"
    table.cell(1, 0).text = "Export"
    table.cell(1, 1).text = "hängt"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class KindTests(SimpleTestCase):
    def test_name_decides_before_the_type(self):
        self.assertEqual(transcripts.kind("application/octet-stream", "Besprechung.VTT"), "vtt")
        self.assertEqual(transcripts.kind("text/plain", "Gespräch.docx"), "docx")
        self.assertEqual(transcripts.kind("text/vtt", ""), "vtt")
        self.assertEqual(transcripts.kind("text/plain", "notiz.txt"), "")

    def test_old_uploads_are_read_again(self):
        self.assertTrue(readable_by_code("application/octet-stream", "a.docx"))
        self.assertTrue(readable_by_code("text/vtt", "a.vtt"))


class VttTests(SimpleTestCase):
    def test_speaker_lines_without_timings(self):
        text = extract(VTT.encode(), "text/vtt", "Besprechung.vtt")
        self.assertEqual(
            text.splitlines(),
            [
                "[00:03] Christian Angermeier: Hallo Anna, schön dass du da bist. "
                "Wie läuft das Projekt?",
                "[00:09] Anna Muster: Gut, aber der Export & Import hängt seit Montag.",
                "[01:02] Christian Angermeier: Dann machen wir ein Ticket.",
                "[1:00:00] Anna Muster: Danke.",
            ],
        )
        self.assertNotIn("-->", text)
        self.assertNotIn("NOTE", text)

    def test_cue_without_speaker_follows_the_previous_one(self):
        raw = (
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nNur Text\n\n"
            "00:00:03.000 --> 00:00:04.000\n<v Bob>Hi</v>\n\n"
            "00:00:05.000 --> 00:00:06.000\nweiter\n"
        )
        self.assertEqual(
            transcripts.vtt_text(raw).splitlines(),
            ["[00:01] Nur Text", "[00:03] Bob: Hi weiter"],
        )

    def test_not_a_vtt_is_refused(self):
        with self.assertRaises(ExtractionError) as caught:
            extract(b"Hallo", "text/vtt", "x.vtt")
        self.assertEqual(caught.exception.reason, "vtt_unreadable")


class DocxTests(SimpleTestCase):
    def test_paragraphs_headings_lists_and_tables(self):
        text = extract(docx_bytes(), "application/octet-stream", "Gespräch.docx")
        self.assertEqual(
            text.splitlines(),
            [
                "# Mitarbeitergespräch",
                "Ziele für 2027 besprochen.",
                "- Schulung buchen",
                "Thema | Ergebnis",
                "Export | hängt",
            ],
        )

    def test_broken_file_is_refused(self):
        with self.assertRaises(ExtractionError) as caught:
            extract(b"kein zip", "", "x.docx")
        self.assertEqual(caught.exception.reason, "docx_unreadable")

    def test_archive_that_unpacks_too_large_is_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("word/document.xml", "<x/>")
            archive.writestr("big.bin", b"\0" * (transcripts.MAX_UNPACKED + 1))
        with self.assertRaises(ExtractionError):
            extract(buffer.getvalue(), "", "bomb.docx")

    def test_long_text_is_cut_with_a_note(self):
        raw = "WEBVTT\n\n" + "".join(
            f"00:00:{i % 60:02d}.000 --> 00:00:{i % 60:02d}.500\n<v {'A' if i % 2 else 'B'}>"
            + "x" * 100
            + "</v>\n\n"
            for i in range(200)
        )
        with mock.patch.object(transcripts, "MAX_CHARS", 1000):
            text = extract(raw.encode(), "text/vtt", "a.vtt")
        self.assertTrue(text.endswith(transcripts.CUT_NOTE))
