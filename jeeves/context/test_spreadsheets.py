"""Spreadsheets in the context index (ADR 0066)."""

import datetime as dt
import io
import re
import tempfile
import zipfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.context import service, spreadsheets
from jeeves.context.extraction import ExtractionError, extract
from jeeves.context.models import Source
from jeeves.storage.models import Upload

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TESTDATA = Path(__file__).parent / "testdata"


def xlsx(sheets: dict[str, list[list]], *, cached: dict[str, str] | None = None) -> bytes:
    """An xlsx built by openpyxl. openpyxl saves formulas without a value; ``cached`` puts in
    the value Excel would have stored, per formula text."""
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    if not cached:
        return buffer.getvalue()
    out = io.BytesIO()
    with zipfile.ZipFile(buffer) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item)
            for formula, value in cached.items():
                # openpyxl writes "<v></v>", "<v/>" or no <v> at all, depending on its XML
                # writer; whichever it is, it becomes the value Excel would have saved.
                data = re.sub(
                    rb"(<f>" + re.escape(formula.encode()) + rb"</f>)(\s*<v\s*/>|\s*<v>\s*</v>)?",
                    rb"\1<v>" + value.encode() + rb"</v>",
                    data,
                )
            dst.writestr(item, data)
    return out.getvalue()


def ods(rows_xml: str, name: str = "Tabelle1") -> bytes:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"'
        ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f'<office:body><office:spreadsheet><table:table table:name="{name}">{rows_xml}'
        "</table:table></office:spreadsheet></office:body></office:document-content>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        archive.writestr("content.xml", content)
    return buffer.getvalue()


class SpreadsheetExtractionTests(SimpleTestCase):
    def test_xlsx_sheets_become_tables_with_calculated_formula_values(self):
        data = xlsx(
            {
                "Bestand": [["Coin", "Menge", "Wert"], ["BTC", 0.25, "=B2*80000"], [None, None]],
                "Leer": [],
                "Käufe": [[dt.datetime(2024, 3, 1), "ETH | Ledger", True]],
            },
            cached={"B2*80000": "20000"},
        )
        text = extract(data, "application/octet-stream", "Crypto_Angermeier.XLSX")
        self.assertIn("## Blatt: Bestand\n\n| Coin | Menge | Wert |\n|---|---|---|", text)
        self.assertIn("| BTC | 0.25 | 20000 |", text)
        self.assertNotIn("B2*80000", text)
        self.assertNotIn("Blatt: Leer", text)
        # A single row is no table; pipes inside a cell cannot break the row apart.
        self.assertIn("## Blatt: Käufe\n\n| 01.03.2024 | ETH / Ledger | WAHR |", text)

    def test_formula_without_saved_value_stays_empty(self):
        text = extract(xlsx({"S": [["a", "=1+1"]]}), XLSX, "x.xlsx")
        self.assertEqual(text, "## Blatt: S\n\n| a |")

    def test_large_sheets_are_cut_and_say_so(self):
        rows = [[f"r{i}"] + list(range(spreadsheets.MAX_COLUMNS + 5)) for i in range(50)]
        with self.settings():
            original = spreadsheets.MAX_ROWS
            spreadsheets.MAX_ROWS = 10
            try:
                text = extract(xlsx({"Gross": rows}), XLSX, "g.xlsm")
            finally:
                spreadsheets.MAX_ROWS = original
        self.assertIn("| r9 |", text)
        self.assertNotIn("| r10 |", text)
        self.assertIn("nur die ersten 10 Zeilen", text)
        self.assertIn(f"nur die ersten {spreadsheets.MAX_COLUMNS} Spalten", text)

    def test_total_size_is_capped(self):
        rows = [["x" * 200] * 10 for _ in range(500)]
        original = spreadsheets.MAX_CHARS
        spreadsheets.MAX_CHARS = 5000
        try:
            text = extract(xlsx({"A": rows, "B": rows}), XLSX, "big.xlsx")
        finally:
            spreadsheets.MAX_CHARS = original
        self.assertLess(len(text), 6000)
        self.assertIn("gekürzt", text)

    def test_legacy_xls(self):
        text = extract((TESTDATA / "sample.xls").read_bytes(), "application/vnd.ms-excel", "a.XLS")
        self.assertIn("## Blatt: Bestand", text)
        self.assertIn("| BTC | 0.25 | 01.03.2024 |", text)
        self.assertIn("| ETH | 3 |", text)

    def test_ods_with_repeated_cells_and_padding_rows(self):
        rows = (
            "<table:table-row><table:table-cell><text:p>Konto</text:p></table:table-cell>"
            '<table:table-cell office:value-type="float" office:value="12.5">'
            "<text:p>12,50</text:p></table:table-cell>"
            '<table:table-cell office:value-type="date" office:date-value="2025-01-31">'
            "<text:p>31.01.25</text:p></table:table-cell>"
            '<table:table-cell table:number-columns-repeated="16000"/></table:table-row>'
            '<table:table-row table:number-rows-repeated="1048000">'
            '<table:table-cell table:number-columns-repeated="16384"/></table:table-row>'
        )
        text = extract(ods(rows), "", "konten.ods")
        self.assertEqual(text, "## Blatt: Tabelle1\n\n| Konto | 12.5 | 31.01.2025 |")

    def test_csv_from_excel_with_semicolon_and_cp1252(self):
        data = "Datum;Betrag;Zweck\n01.02.2025;12,30;Café\n".encode("cp1252")
        text = extract(data, "text/csv", "umsatz.CSV")
        self.assertIn("| Datum | Betrag | Zweck |", text)
        self.assertIn("| 01.02.2025 | 12,30 | Café |", text)

    def test_broken_or_encrypted_file_is_unreadable(self):
        for name in ("kaputt.xlsx", "kaputt.xls", "kaputt.ods"):
            with self.subTest(name), self.assertRaises(ExtractionError) as caught:
                extract(b"PK\x03\x04 nope", "", name)
            self.assertEqual(caught.exception.reason, "spreadsheet_unreadable")

    def test_entity_expansion_is_refused(self):
        bomb = (
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaaaaaaaa">'
            '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:'
            'xmlns:office:1.0">'
            "&b;</office:document-content>"
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("content.xml", bomb)
        with self.assertRaises(ExtractionError):
            extract(buffer.getvalue(), "", "bomb.ods")

    def test_kind_by_name_before_type(self):
        self.assertEqual(spreadsheets.kind("application/octet-stream", "A.XLSM"), "xlsx")
        self.assertEqual(spreadsheets.kind(XLSX, ""), "xlsx")
        self.assertEqual(spreadsheets.kind("application/vnd.ms-excel", "x"), "xls")
        self.assertEqual(spreadsheets.kind("text/plain", "notiz.txt"), "")
        self.assertEqual(spreadsheets.kind("application/pdf", "a.pdf"), "")


class ReextractTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storages = {
            "default": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
                "OPTIONS": {"location": tmp.name},
            },
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
        override = override_settings(STORAGES=storages)
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user("christian")

    def upload(self, name, content_type, data, sha="a"):
        upload = Upload(
            sha256=sha * 64,
            original_name=name,
            content_type=content_type,
            size=len(data),
            uploaded_by=self.user,
        )
        upload.file.save(name, ContentFile(data), save=True)
        return upload

    def empty_source(self, upload, status=Source.Status.EMPTY):
        return Source.objects.create(
            urn=str(upload.urn), kind="upload", title=upload.original_name, status=status
        )

    def test_command_reads_spreadsheets_that_were_stored_without_text(self):
        sheet = self.upload("Crypto_Angermeier.XLSX", XLSX, xlsx({"S": [["BTC", 0.25]]}))
        self.empty_source(sheet)
        image = self.upload("foto.png", "image/png", b"\x89PNG", sha="b")
        self.empty_source(image)
        gone = self.upload("alt.xlsx", XLSX, xlsx({"S": [["x"]]}), sha="c")
        self.empty_source(gone, status=Source.Status.REMOVED)

        self.assertEqual([u.pk for u in service.reextract_candidates()], [sheet.pk])
        out = io.StringIO()
        call_command("reextract_uploads", stdout=out)
        source = Source.objects.get(urn=str(sheet.urn))
        # Keywords now, the scheduled reindex job embeds; the deploy never waits for it.
        self.assertEqual(source.status, Source.Status.KEYWORDS_ONLY)
        self.assertEqual(source.error_type, "embedding_pending")
        self.assertIn("BTC", service.text_for(str(sheet.urn)))
        self.assertEqual(Source.objects.get(urn=str(image.urn)).status, Source.Status.EMPTY)
        self.assertEqual(Source.objects.get(urn=str(gone.urn)).status, Source.Status.REMOVED)
        self.assertIn("1 uploads without text in a readable format, 1 indexed.", out.getvalue())

        out = io.StringIO()
        call_command("reextract_uploads", stdout=out)
        self.assertIn("0 uploads", out.getvalue())

    def test_dry_run_reads_nothing(self):
        sheet = self.upload("a.xlsx", XLSX, xlsx({"S": [["x"]]}))
        self.empty_source(sheet)
        out = io.StringIO()
        call_command("reextract_uploads", "--dry-run", stdout=out)
        self.assertIn("a.xlsx", out.getvalue())
        self.assertEqual(Source.objects.get(urn=str(sheet.urn)).status, Source.Status.EMPTY)
