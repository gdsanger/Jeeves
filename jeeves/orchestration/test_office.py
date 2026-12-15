"""Office documents in the brand of a context (ADR 0089)."""

from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from docx import Document
from PIL import Image

from jeeves.audit.models import AuditEntry
from jeeves.connections.catalogue import ToolSpec, classify_tool, sync_tools
from jeeves.connections.mcp_client import ToolResult
from jeeves.connections.models import Connection, Tool
from jeeves.documents.models import Brand
from jeeves.orchestration import matters, office
from jeeves.orchestration.models import WebResearch
from jeeves.orchestration.service import OfferError

KIGIS_CI = {
    "firmenname": "Beispiel GmbH",
    "primaerfarbe": "#00336b",
    "akzentfarbe": "#0CC",
    "textfarbe": "#1F2933",
    "schrift_text": "Inter",
    "anschrift": "Musterweg 1\n12345 Musterstadt\nDeutschland",
    "telefon": "+49 30 1234567",
    "email": "info@example.org",
    "handelsregister": "HRB 99999",
    "registergericht": "Amtsgericht Musterstadt",
    "ust_id": "DE000000000",
    "inhaber_geschaeftsfuehrer": "Erika Mustermann",
    "iban": "DE00 0000 0000 0000 0000 00",
}


def png(name="logo.png", fmt="PNG", size=(300, 60)) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    Image.new("RGB", size, (0, 51, 107)).save(buffer, fmt)
    return SimpleUploadedFile(name, buffer.getvalue())


class BrandChoiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        for label in ("privat", "perculasoft"):
            Brand.objects.create(label=label, name=label.title())

    def test_one_matching_label_is_suggested(self):
        self.assertEqual(office.suggested(["Perculasoft", "kunde-x"]), "perculasoft")

    def test_none_or_several_leave_it_to_the_person(self):
        self.assertEqual(office.suggested([]), "")
        self.assertEqual(office.suggested(["gds"]), "")
        self.assertEqual(office.suggested(["privat", "perculasoft"]), "")

    def test_resolve(self):
        self.assertEqual(office.resolve("PRIVAT").label, "privat")
        self.assertEqual(office.resolve("neutral").name, "Jeeves")
        for choice, reason in (("", "pick_brand"), ("isartec", "unknown_brand")):
            with self.assertRaises(OfferError) as caught:
                office.resolve(choice)
            self.assertEqual(caught.exception.reason, reason)


class SaveBrandTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def save(self, **kwargs):
        fields = {"label": "GDS", "name": "GDS mbH", "primary_color": "#C20F2F"}
        return office.save_brand(brand=None, fields=fields, by_user=self.user, **kwargs)

    def test_saves_with_logo_through_storage_and_audits(self):
        brand = self.save(logo=png())
        self.assertEqual(brand.label, "gds")
        self.assertEqual(brand.logo.original_name, "logo.png")
        self.assertTrue(AuditEntry.objects.filter(action="documents.brand_created").exists())
        content = office.sample_word(brand)[1]
        doc = Document(io.BytesIO(content))
        self.assertEqual(len(doc.inline_shapes), 1)  # logo in the title block

    def test_refuses_svg_gif_and_garbage(self):
        svg = SimpleUploadedFile("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>")
        for logo, reason in (
            (svg, "logo_unreadable"),
            (png("logo.gif", "GIF"), "logo_type"),
        ):
            with self.assertRaises(OfferError) as caught:
                self.save(logo=logo)
            self.assertEqual(caught.exception.reason, reason)
        self.assertFalse(Brand.objects.exists())

    def test_neutral_is_reserved(self):
        with self.assertRaises(OfferError):
            office.save_brand(
                brand=None, fields={"label": "neutral", "name": "x"}, by_user=self.user
            )

    def test_import_command(self):
        with tempfile.TemporaryDirectory() as folder:
            Image.new("RGB", (200, 50)).save(Path(folder) / "gds.png")
            data = [{"label": "gds", "name": "GDS mbH", "logo": "gds.png"}]
            (Path(folder) / "brands.json").write_text(json.dumps(data))
            call_command(
                "import_brands",
                str(Path(folder) / "brands.json"),
                user="christian",
                stdout=io.StringIO(),
            )
            data[0]["name"] = "GDS"
            (Path(folder) / "brands.json").write_text(json.dumps(data))
            call_command(
                "import_brands",
                str(Path(folder) / "brands.json"),
                user="christian",
                stdout=io.StringIO(),
            )
        brand = Brand.objects.get()
        self.assertEqual(brand.name, "GDS")
        self.assertIsNotNone(brand.logo_id)


class KigisTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def test_mapping_builds_sender_and_footer(self):
        values = office.values_from_kigis_ci(KIGIS_CI)
        self.assertEqual(values["primary_color"], "#00336B")
        self.assertEqual(values["accent_color"], "#00CCCC")
        self.assertEqual(values["body_font"], "Inter")
        self.assertNotIn("secondary_color", values)
        self.assertNotIn("Deutschland", values["sender"])
        self.assertIn(
            "HRB 99999, Amtsgericht Musterstadt · USt-IdNr. DE000000000", values["footer"]
        )
        self.assertIn("Inhaber: Erika Mustermann", values["footer"])

    def test_needs_an_active_connection_and_a_read_tool(self):
        with self.assertRaises(OfferError) as caught:
            office.kigis_values(by_user=self.user)
        self.assertEqual(caught.exception.reason, "no_connection")
        conn = Connection.objects.create(
            name="KiGis", slug="kigis", kind="mcp", config={"url": "https://kigis.example.com/mcp/"}
        )
        sync_tools(conn, [ToolSpec(office.KIGIS_CI_TOOL)], on_behalf_of=self.user)
        with self.assertRaises(OfferError) as caught:
            office.kigis_values(by_user=self.user)
        self.assertEqual(caught.exception.reason, "tool_not_classified")
        tool = Tool.objects.get(connection=conn, name=office.KIGIS_CI_TOOL)
        classify_tool(tool, Tool.Classification.READ, by_user=self.user)
        result = ToolResult(is_error=False, texts=[json.dumps(KIGIS_CI)])
        with mock.patch("jeeves.orchestration.office.call_tool", return_value=result) as call:
            values = office.kigis_values(by_user=self.user)
        call.assert_called_once()
        self.assertEqual(call.call_args.args[2], {})
        self.assertEqual(values["name"], "Beispiel GmbH")
        self.assertFalse(Brand.objects.exists())  # only fills the form


class DocumentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.brand = Brand.objects.create(label="perculasoft", name="Beispiel GmbH")
        self.research = WebResearch.objects.create(
            question="Frage?",
            status=WebResearch.Status.READY,
            title="Bericht",
            answer="Kurz.",
            report="## Teil\n\n- eins\n- zwei",
            contexts=["perculasoft"],
            on_behalf_of=self.user,
            finished_at=timezone.now(),
        )

    def test_research_report_without_any_model_call(self):
        with mock.patch("jeeves.ai.gateway._call", side_effect=AssertionError("model called")):
            filename, content = office.research_word(self.research, self.brand)
        self.assertEqual(filename, "bericht.docx")
        doc = Document(io.BytesIO(content))
        texts = [p.text for p in doc.paragraphs]
        self.assertEqual(texts[0], "Bericht")
        self.assertIn("Kurzantwort", texts)
        self.assertIn("Teil", texts)

    def test_research_must_be_ready(self):
        self.research.status = WebResearch.Status.RUNNING
        with self.assertRaises(OfferError):
            office.research_word(self.research, self.brand)

    def test_matter_needs_a_summary(self):
        matter = matters.create("Umzug", by_user=self.user, contexts=["privat"])
        with self.assertRaises(OfferError) as caught:
            office.matter_word(matter, self.brand)
        self.assertEqual(caught.exception.reason, "no_summary")
        stand = {
            "summary": "Es geht um **Kisten**.",
            "open_points": ["Termin"],
            "at": timezone.now(),
        }
        with mock.patch.object(office.matter_service, "latest_summary", return_value=stand):
            filename, content = office.matter_word(matter, self.brand)
        texts = [p.text for p in Document(io.BytesIO(content)).paragraphs]
        self.assertEqual(filename, "umzug.docx")
        self.assertIn("Es geht um Kisten.", texts)
        self.assertIn("Offen", texts)


class PageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.research = WebResearch.objects.create(
            question="Frage?",
            status=WebResearch.Status.READY,
            title="Bericht",
            report="Text.",
            contexts=["gds"],
            on_behalf_of=self.user,
        )

    def test_create_and_edit_brand(self):
        response = self.client.post(
            reverse("web:brands"),
            {
                "label": "gds",
                "name": "GDS mbH",
                "primary_color": "#C20F2F",
                "secondary_color": "#4A4F55",
                "accent_color": "#C20F2F",
                "text_color": "#1A1A1A",
                "light_color": "#FBEAEC",
                "heading_font": "Arial",
                "body_font": "Arial",
                "footer": "GDS mbH · www.gdsinfo.de",
                "logo": png(),
            },
        )
        brand = Brand.objects.get()
        self.assertRedirects(response, reverse("web:brand", args=[brand.pk]))
        page = self.client.get(reverse("web:brands"))
        self.assertContains(page, "GDS mbH")
        self.assertContains(page, reverse("web:brand_logo", args=[brand.pk]))
        logo = self.client.get(reverse("web:brand_logo", args=[brand.pk]))
        self.assertEqual(logo["X-Content-Type-Options"], "nosniff")

    def test_bad_colour_is_a_form_error(self):
        response = self.client.post(
            reverse("web:brands"), {"label": "gds", "name": "x", "primary_color": "rot"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Brand.objects.exists())

    def test_research_page_preselects_the_context_brand(self):
        Brand.objects.create(label="gds", name="GDS mbH")
        page = self.client.get(reverse("web:research", args=[self.research.pk]))
        self.assertContains(page, '<option value="gds" selected>GDS mbH</option>', html=True)

    def test_word_download(self):
        url = reverse("web:research_word", args=[self.research.pk])
        response = self.client.get(url, {"marke": "neutral"})
        self.assertEqual(response["Content-Type"], office.word.CONTENT_TYPE)
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertRedirects(self.client.get(url), reverse("web:research", args=[self.research.pk]))

    def test_someone_elses_research_is_404(self):
        other = get_user_model().objects.create_user("fremd", password="pw")
        self.client.force_login(other)
        url = reverse("web:research_word", args=[self.research.pk])
        self.assertEqual(self.client.get(url, {"marke": "neutral"}).status_code, 404)

    def test_sample(self):
        response = self.client.get(reverse("web:brand_sample", args=["neutral"]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get(reverse("web:brand_sample", args=["x"])).status_code, 404)
