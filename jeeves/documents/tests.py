"""Document model, Markdown conversion and the Word renderer (ADR 0089)."""

from __future__ import annotations

import io
import re
import zipfile

from django.test import SimpleTestCase
from docx import Document

from jeeves.documents import markdown, word
from jeeves.documents.model import MAX_TABLE_ROWS, DocumentInvalid, validate
from jeeves.documents.models import Brand

REPORT = """# Bericht

**Frage:** Was gilt? Siehe [Quelle](https://example.org/a) und [böse](javascript:alert(1)).

## Kurzantwort

Text mit `code` und _kursiv_.

### Teil

1. eins
2. zwei
   - darunter

- A
- B

| Spalte | Wert |
|---|---|
| a | =SUMME(A1) |
| b | { PAGE } |

> Zitat

```
roh *nicht fett*
```
"""


def brand(**fields) -> Brand:
    item = Brand.neutral()
    item.name, item.primary_color, item.accent_color = "Beispiel GmbH", "#00336B", "#00C2CC"
    item.footer = "Beispiel GmbH · Musterstadt\nHRB 99999"
    for key, value in fields.items():
        setattr(item, key, value)
    return item


class MarkdownTests(SimpleTestCase):
    def document(self, text=REPORT, title="Bericht"):
        return markdown.document(text, title=title, subtitle="Web-Recherche", date="15.12.2026")

    def test_title_heading_dropped_and_levels_moved_up(self):
        doc = self.document()
        headings = [
            (b["level"], b["text"][0]["text"]) for b in doc["blocks"] if b["type"] == "heading"
        ]
        self.assertEqual(headings, [(1, "Kurzantwort"), (2, "Teil")])

    def test_inline_marks_and_only_https_links(self):
        first = self.document()["blocks"][0]["text"]
        self.assertEqual(first[0], {"text": "Frage:", "bold": True})
        self.assertIn({"text": "Quelle", "url": "https://example.org/a"}, first)
        self.assertFalse(any("javascript" in r.get("url", "") for r in first))
        self.assertIn("javascript:alert(1)", "".join(r["text"] for r in first))

    def test_lists_tables_quotes_and_code(self):
        kinds = [b["type"] for b in self.document()["blocks"]]
        self.assertEqual(
            kinds,
            [
                "paragraph",
                "heading",
                "paragraph",
                "heading",
                "list",
                "list",
                "table",
                "quote",
                "code",
            ],
        )
        lists = [b for b in self.document()["blocks"] if b["type"] == "list"]
        self.assertTrue(lists[0]["ordered"])
        self.assertEqual([i["level"] for i in lists[0]["items"]], [0, 0, 1])
        code = [b for b in self.document()["blocks"] if b["type"] == "code"][0]
        self.assertEqual(code["code"], "roh *nicht fett*")

    def test_control_characters_dropped(self):
        doc = markdown.document("Text\x00 mit\x0b Steuerzeichen", title="T\x01itel")
        self.assertEqual(doc["title"], "Titel")
        self.assertEqual(doc["blocks"][0]["text"][0]["text"], "Text mit Steuerzeichen")

    def test_a_table_too_big_stays_whole_as_text(self):
        rows = "\n".join(f"| {i} | x |" for i in range(MAX_TABLE_ROWS + 1))
        doc = markdown.document(f"| a | b |\n|---|---|\n{rows}", title="T")
        self.assertEqual(doc["blocks"][0]["type"], "code")
        self.assertIn(f"| {MAX_TABLE_ROWS} | x |", doc["blocks"][0]["code"])

    def test_validate_refuses_foreign_structure(self):
        with self.assertRaises(DocumentInvalid):
            validate({"version": 1, "kind": "bericht", "title": "x", "blocks": [{"type": "html"}]})
        with self.assertRaises(DocumentInvalid):
            validate({"version": 2, "kind": "bericht", "title": "x", "blocks": []})


class WordTests(SimpleTestCase):
    def render(self, **brand_fields) -> bytes:
        doc = markdown.document(
            REPORT, title="Bericht", subtitle="Web-Recherche", date="15.12.2026"
        )
        return word.render(doc, brand(**brand_fields))

    def xml(self, content: bytes, name="word/document.xml") -> str:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return archive.read(name).decode()

    def test_brand_sets_colours_fonts_title_and_footer(self):
        content = self.render(heading_font="Georgia")
        doc = Document(io.BytesIO(content))
        self.assertEqual(doc.paragraphs[0].text, "Bericht")
        self.assertEqual(doc.paragraphs[0].style.name, "Title")
        heading = doc.styles["Heading 1"]
        self.assertEqual(str(heading.font.color.rgb), "00336B")
        self.assertEqual(heading.font.name, "Georgia")
        self.assertIn("C2CC", self.xml(content))  # accent rule under the title block
        footer = "\n".join(p.text for p in doc.sections[0].footer.paragraphs)
        self.assertIn("HRB 99999", footer)
        self.assertIn("Seite", footer)
        self.assertEqual(doc.core_properties.author, "Beispiel GmbH")

    def test_table_header_in_primary_colour(self):
        doc = Document(io.BytesIO(self.render()))
        table = doc.tables[0]
        self.assertEqual(table.rows[0].cells[0].text, "Spalte")
        self.assertIn('w:fill="00336B"', table.rows[0].cells[0]._tc.xml)

    def test_text_never_becomes_a_field_formula_or_foreign_link(self):
        content = self.render()
        body = self.xml(content)
        self.assertEqual(re.findall(r"<w:instrText[^>]*>([^<]*)<", body), [])
        footer_fields = re.findall(
            r"<w:instrText[^>]*>([^<]*)<", self.xml(content, "word/footer1.xml")
        )
        self.assertEqual([f.strip() for f in footer_fields], ["PAGE", "NUMPAGES"])
        self.assertIn("=SUMME(A1)", body)
        self.assertIn("{ PAGE }", body)
        rels = self.xml(content, "word/_rels/document.xml.rels")
        self.assertIn("https://example.org/a", rels)
        self.assertNotIn("javascript", rels)

    def test_numbered_lists_restart(self):
        doc = markdown.document("1. a\n2. b\n\nText\n\n1. c\n2. d", title="T")
        content = word.render(doc, brand())
        ids = re.findall(r'<w:numId w:val="(\d+)"/>', self.xml(content))
        self.assertEqual(len(set(ids)), 2)

    def test_neutral_brand_without_logo_renders(self):
        doc = markdown.document("Nur Text.", title="T")
        content = word.render(doc, Brand.neutral())
        header = self.xml(content, "word/header1.xml")
        self.assertIn("Jeeves", header)
