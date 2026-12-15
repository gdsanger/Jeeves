"""Document model, Markdown conversion and the Word renderer (ADR 0089)."""

from __future__ import annotations

import io
import re
import zipfile

from django.test import SimpleTestCase
from docx import Document

from jeeves.documents import html, markdown, word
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


def text_of(runs) -> str:
    return "".join(run["text"] for run in runs)


class HtmlTests(SimpleTestCase):
    PAGE = """<html><head><title>Notiz</title><style>p{color:red}</style>
<script>alert(1)</script></head><body>
<h1>Notiz</h1><h2>Teil</h2><h5>Tief</h5>
<p>Ein <b>fetter</b> und <i>kursiver</i> Satz mit <a href="https://example.org/x">Link</a>
und <a href="javascript:alert(1)">bösem Link</a>.<br>Neue Zeile</p>
<ul><li>eins<ul><li>darunter</li></ul></li><li>zwei</li></ul>
<ol><li>erstens</li></ol>
<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>=SUMME(A1)</td></tr></table>
<blockquote>Zitat</blockquote><pre>roh  <b>x</b></pre>
</body></html>"""

    def test_blocks_from_html(self):
        content, title = html.blocks(self.PAGE)
        self.assertEqual(title, "Notiz")
        kinds = [b["type"] for b in content]
        self.assertEqual(
            kinds,
            [
                "heading",
                "heading",
                "heading",
                "paragraph",
                "list",
                "list",
                "table",
                "quote",
                "code",
            ],
        )
        self.assertNotIn("alert", str(content[:3]) + str(content[3]))
        paragraph = content[3]["text"]
        self.assertTrue(any(r.get("bold") and r["text"] == "fetter" for r in paragraph))
        self.assertTrue(any(r.get("italic") for r in paragraph))
        links = [r.get("url") for r in paragraph if r.get("url")]
        self.assertEqual(links, ["https://example.org/x"])
        self.assertIn("\n", text_of(paragraph))
        items = content[4]["items"]
        self.assertEqual([i["level"] for i in items], [0, 1, 0])
        self.assertTrue(content[5]["ordered"])
        table = content[6]
        self.assertEqual([text_of(c) for c in table["header"]], ["A", "B"])
        self.assertEqual(text_of(table["rows"][0][1]), "=SUMME(A1)")
        self.assertIn("roh", content[8]["code"])

    def test_document_from_html_validates(self):
        content, title = html.blocks(self.PAGE)
        doc = markdown.assemble(content, title=title, date="15.12.2026")
        self.assertNotEqual(doc["blocks"][0].get("text"), [{"text": "Notiz"}])
        self.assertTrue(all(b.get("level", 1) <= 3 for b in doc["blocks"]))
        Document(io.BytesIO(word.render(doc, brand())))

    def test_broken_html_never_raises(self):
        content, title = html.blocks("<p>offen <b>fett <table><tr><td>x")
        self.assertEqual(title, "")
        self.assertTrue(content)


class PlainTextTests(SimpleTestCase):
    def test_paragraphs_by_blank_lines_and_no_markup(self):
        content = markdown.plain_blocks(
            "Erste Zeile\nzweite Zeile\n\n\n**nicht fett** # kein Titel"
        )
        self.assertEqual(len(content), 2)
        self.assertEqual(text_of(content[0]["text"]), "Erste Zeile\nzweite Zeile")
        self.assertEqual(content[1]["text"], [{"text": "**nicht fett** # kein Titel"}])


class LetterTests(SimpleTestCase):
    def letter(self, **fields):
        doc = markdown.assemble(
            markdown.plain_blocks("Sehr geehrte Damen und Herren,\n\nich widerspreche."),
            title="Widerspruch",
            date="15. Dezember 2026",
            kind="brief",
        )
        doc["recipient"] = ["Beispiel Versicherung AG", "Postfach 1", "12345 Musterstadt"]
        doc.update(fields)
        validate(doc)
        return Document(io.BytesIO(word.render(doc, brand(**self.brand_fields))))

    brand_fields = {"sender": "Max Muster\nMusterweg 1\n12345 Musterstadt", "signature": ""}

    def text(self, document):
        parts = [p.text for p in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                parts.extend(cell.text for cell in row.cells)
        return "\n".join(parts)

    def test_letter_has_address_subject_date_and_signature(self):
        document = self.letter()
        text = self.text(document)
        self.assertIn("Beispiel Versicherung AG", text)
        self.assertIn("Max Muster · Musterweg 1 · 12345 Musterstadt", text)
        self.assertIn("15. Dezember 2026", text)
        self.assertIn("Widerspruch", text)
        self.assertIn("ich widerspreche.", text)
        # Without a signature the first sender line signs the letter.
        self.assertEqual(document.paragraphs[-1].text, "Max Muster")
        section = document.sections[0]
        self.assertTrue(section.different_first_page_header_footer)
        header = "\n".join(
            cell.text
            for table in section.first_page_header.tables
            for row in table.rows
            for cell in row.cells
        )
        self.assertIn("Beispiel GmbH", header)

    def test_signature_of_brand(self):
        self.assertEqual(word.signature_of(brand(signature="Christian")), "Christian")
        self.assertEqual(word.signature_of(brand(sender="")), "Beispiel GmbH")

    def test_recipient_is_limited(self):
        doc = markdown.assemble([], title="Brief", kind="brief")
        doc["recipient"] = ["x"] * 11
        with self.assertRaises(DocumentInvalid):
            validate(doc)
