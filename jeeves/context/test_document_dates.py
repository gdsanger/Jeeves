"""The date a document carries: read by code, ranked by reader, kept for the person (ADR 0147)."""

from __future__ import annotations

from datetime import date

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from jeeves.context import document_dates, service
from jeeves.context.models import Source
from jeeves.storage.service import store

UPLOADED = date(2026, 12, 29)


class FindTests(SimpleTestCase):
    def find(self, text, **kwargs):
        return document_dates.find(text, uploaded_on=UPLOADED, **kwargs)

    def test_reads_the_ways_a_document_names_its_date(self):
        for text, expected in {
            "Rechnungsdatum: 31.08.2026": date(2026, 8, 31),
            "Rechnungsdatum\n31.08.26": date(2026, 8, 31),
            "Rechnung vom 3. September 2026": date(2026, 9, 3),
            "Hausverwaltung Müller\nLandshut, den 12. Dezember 2026\nSehr": date(2026, 12, 12),
            "Landshut, 12.12.2026": date(2026, 12, 12),
            "Datum 01.02.2026": date(2026, 2, 1),
            "Invoice date: 2026-03-04": date(2026, 3, 4),
            "Finanzamt\n\n5. März 2026\n\nBescheid": date(2026, 3, 5),
        }.items():
            with self.subTest(text):
                self.assertEqual(self.find(text), expected)

    def test_other_dates_are_not_the_documents(self):
        for text in (
            "Geburtsdatum: 03.05.1980",
            "Fälligkeitsdatum: 01.12.2026",
            "Lieferdatum 01.12.2026",
            "Wir haben am 01.12.2026 telefoniert.",
            "Rechnungsdatum: 31.02.2026",
            "Datum: 05.01.2027",  # after the upload
            "",
        ):
            with self.subTest(text):
                self.assertIsNone(self.find(text))

    def test_the_label_wins_over_an_earlier_plain_date(self):
        text = "Datum: 01.10.2026\nRechnungsdatum: 02.10.2026"
        self.assertEqual(self.find(text), date(2026, 10, 2))

    def test_a_mail_file_is_dated_by_its_header(self):
        text = "Betreff: x\nDatum: 14.12.2026 14:56\n\nRechnungsdatum: 01.02.2026"
        self.assertEqual(self.find(text, mail_file=True), date(2026, 12, 14))


class SetTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def upload(self, text, name="rechnung.txt"):
        upload, _ = store(SimpleUploadedFile(name, text.encode()), uploaded_by=self.user)
        service.index_upload(upload, embed=False)
        return upload

    def source(self, upload):
        return Source.objects.get(urn=str(upload.urn))

    def test_an_upload_gets_the_date_of_its_text(self):
        source = self.source(self.upload("Rechnungsdatum: 31.08.2025"))
        self.assertEqual(source.document_date, date(2025, 8, 31))
        self.assertEqual(source.document_date_by, "text")

    def test_a_weaker_reader_never_replaces_a_stronger_one(self):
        upload = self.upload("Rechnungsdatum: 31.08.2025")
        urn = str(upload.urn)
        service.archive_source(urn, title="Rechnung", fields={"document_date": "2025-08-30"})
        service.index_upload(upload, embed=False)
        source = self.source(upload)
        self.assertEqual(source.document_date, date(2025, 8, 30))
        self.assertEqual(source.document_date_by, "archive")

    def test_a_persons_date_stays_also_when_cleared(self):
        upload = self.upload("Rechnungsdatum: 31.08.2025")
        urn = str(upload.urn)
        self.assertTrue(service.set_document_date(urn, None, by="person"))
        service.archive_source(urn, title="Rechnung", fields={"document_date": "2025-08-30"})
        service.index_upload(upload, embed=False)
        call_command("read_document_dates", verbosity=0)
        source = self.source(upload)
        self.assertIsNone(source.document_date)
        self.assertEqual(source.document_date_by, "person")

    def test_the_stock_is_dated_from_archive_and_text(self):
        archived = self.upload("Beleg ohne Datum")
        written = self.upload("Rechnungsdatum: 31.08.2025", "b.txt")
        unknown = self.upload("Kein Datum weit und breit", "c.txt")
        Source.objects.filter(urn=str(archived.urn)).update(
            metadata={"archive": {"document_date": "2025-07-01"}}
        )
        Source.objects.update(document_date=None, document_date_by="")
        self.assertEqual(service.backfill_document_dates(), (3, 2))
        self.assertEqual(self.source(archived).document_date, date(2025, 7, 1))
        self.assertEqual(self.source(written).document_date, date(2025, 8, 31))
        self.assertIsNone(self.source(unknown).document_date)

    def test_a_vision_reading_gives_its_date_or_the_one_in_its_text(self):
        for name, read, expected, by in (
            ("a.txt", "2025-05-04", date(2025, 5, 4), "vision"),
            ("b.txt", "", date(2025, 5, 3), "text"),
        ):
            with self.subTest(name):
                upload = self.upload(f"platzhalter {name}", name)
                Source.objects.filter(urn=str(upload.urn)).update(status=Source.Status.EMPTY)
                service.index_reading(
                    str(upload.urn),
                    description="Beleg",
                    text="Datum: 03.05.2025",
                    document_date=read,
                )
                source = self.source(upload)
                self.assertEqual((source.document_date, source.document_date_by), (expected, by))
