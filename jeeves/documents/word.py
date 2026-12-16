"""The Word renderer: document model + brand → .docx (ADR 0089).

Only code decides the look: page, styles, title block, header and footer come from the brand.
Text from the document is written as plain runs; the only fields are the page numbers this code
adds, the only links are ``https://`` targets the model already checked.
"""

from __future__ import annotations

import io
import logging

from docx import Document as new_document
from docx.enum.table import WD_ROW_HEIGHT_RULE, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor

from .model import clean_text, safe_url, validate

logger = logging.getLogger(__name__)

CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
LOGO_TYPES = ("PNG", "JPEG")
CODE_FONT = "Consolas"
_PAGE_WIDTH, _PAGE_HEIGHT = Mm(210), Mm(297)
_MARGIN_LEFT, _MARGIN_RIGHT = Mm(25), Mm(20)
_TEXT_WIDTH = _PAGE_WIDTH - _MARGIN_LEFT - _MARGIN_RIGHT


def _hex(color: str) -> str:
    return color.lstrip("#").upper()


def _rgb(color: str) -> RGBColor:
    return RGBColor.from_string(_hex(color))


def _fonts(rpr_owner, name: str) -> None:
    """Set a font for every script and drop theme fonts, which would win over the name."""
    rpr = rpr_owner.get_or_add_rPr()
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.insert(0, fonts)
    for attribute in list(fonts.attrib):
        if "Theme" in attribute:
            del fonts.attrib[attribute]
    for key in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        fonts.set(qn(key), name)


def _style(document, name: str, *, font: str, size: float, color: str, bold=None, italic=None):
    style = document.styles[name]
    _fonts(style.element, font)
    style.font.size = Pt(size)
    style.font.color.rgb = _rgb(color)
    if bold is not None:
        style.font.bold = bold
    if italic is not None:
        style.font.italic = italic
    return style


def _no_border(style) -> None:
    ppr = style.element.pPr
    if ppr is not None:
        for border in ppr.findall(qn("w:pBdr")):
            ppr.remove(border)


def _border(paragraph, side: str, color: str, size: int = 8) -> None:
    ppr = paragraph._p.get_or_add_pPr()
    borders = ppr.find(qn("w:pBdr"))
    if borders is None:
        borders = OxmlElement("w:pBdr")
        ppr.append(borders)
    line = OxmlElement(f"w:{side}")
    line.set(qn("w:val"), "single")
    line.set(qn("w:sz"), str(size))
    line.set(qn("w:space"), "4")
    line.set(qn("w:color"), _hex(color))
    borders.append(line)


def _shade(cell, color: str) -> None:
    tcpr = cell._tc.get_or_add_tcPr()
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), _hex(color))
    tcpr.append(shading)


def _field(paragraph, instruction: str) -> None:
    """A field this code writes (page numbers only); document text never becomes a field."""
    for kind, text in (("begin", None), (None, instruction), ("end", None)):
        run = paragraph.add_run()
        if kind:
            char = OxmlElement("w:fldChar")
            char.set(qn("w:fldCharType"), kind)
            run._r.append(char)
        else:
            instr = OxmlElement("w:instrText")
            instr.set(qn("xml:space"), "preserve")
            instr.text = f" {text} "
            run._r.append(instr)


def _hyperlink(paragraph, text: str, url: str, color: str):
    part = paragraph.part
    rel = part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rel)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    rcolor = OxmlElement("w:color")
    rcolor.set(qn("w:val"), _hex(color))
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    rpr.append(rcolor)
    rpr.append(underline)
    run.append(rpr)
    node = OxmlElement("w:t")
    node.set(qn("xml:space"), "preserve")
    node.text = text
    run.append(node)
    link.append(run)
    paragraph._p.append(link)
    return link


class _Writer:
    def __init__(self, brand):
        self.brand = brand
        self.doc = new_document()

    # Runs -----------------------------------------------------------------------------------

    def runs(self, paragraph, runs: list[dict], *, bold=False, color: str | None = None):
        for run in runs:
            text = clean_text(run.get("text", ""))
            if not text:
                continue
            url = safe_url(run.get("url", ""))
            if url:
                _hyperlink(paragraph, text, url, self.brand.accent_color)
                continue
            out = paragraph.add_run(text)
            out.bold = bool(run.get("bold")) or bold or None
            out.italic = bool(run.get("italic")) or None
            if run.get("code"):
                _fonts(out._r, CODE_FONT)
                out.font.size = Pt(9)
            if color:
                out.font.color.rgb = _rgb(color)

    # Page, styles, header and footer -------------------------------------------------------

    def setup(self, title: str) -> None:
        brand, doc = self.brand, self.doc
        section = doc.sections[0]
        section.page_width, section.page_height = _PAGE_WIDTH, _PAGE_HEIGHT
        section.left_margin, section.right_margin = _MARGIN_LEFT, _MARGIN_RIGHT
        section.top_margin, section.bottom_margin = Mm(22), Mm(22)
        section.header_distance, section.footer_distance = Mm(10), Mm(10)

        normal = _style(doc, "Normal", font=brand.body_font, size=10.5, color=brand.text_color)
        normal.paragraph_format.space_after = Pt(6)
        normal.paragraph_format.line_spacing = 1.15
        language = normal.element.get_or_add_rPr()
        lang = OxmlElement("w:lang")
        lang.set(qn("w:val"), "de-DE")
        language.append(lang)

        title_style = _style(
            doc, "Title", font=brand.heading_font, size=24, color=brand.primary_color, bold=True
        )
        _no_border(title_style)
        title_style.paragraph_format.space_after = Pt(4)
        _style(doc, "Subtitle", font=brand.body_font, size=13, color=brand.secondary_color)
        sizes = {1: 16, 2: 13, 3: 11.5}
        for level, size in sizes.items():
            color = brand.primary_color if level < 3 else brand.secondary_color
            style = _style(
                doc,
                f"Heading {level}",
                font=brand.heading_font,
                size=size,
                color=color,
                bold=True,
                italic=False,
            )
            style.paragraph_format.space_before = Pt({1: 16, 2: 12, 3: 10}[level])
            style.paragraph_format.space_after = Pt(4)
            style.paragraph_format.keep_with_next = True
        quote = _style(
            doc, "Quote", font=brand.body_font, size=10.5, color=brand.secondary_color, italic=True
        )
        quote.paragraph_format.left_indent = Mm(6)

        doc.core_properties.title = title
        doc.core_properties.author = brand.name
        doc.core_properties.language = "de-DE"

        section.different_first_page_header_footer = True
        self._header(section, title)
        for footer in (section.footer, section.first_page_footer):
            self._footer(footer)

    def _header(self, section, title: str) -> None:
        paragraph = section.header.paragraphs[0]
        paragraph.paragraph_format.tab_stops.add_tab_stop(_TEXT_WIDTH, WD_TAB_ALIGNMENT.RIGHT)
        run = paragraph.add_run(title)
        run.font.size = Pt(8.5)
        run.font.color.rgb = _rgb(self.brand.secondary_color)
        paragraph.add_run("\t")
        if not self._logo(paragraph.add_run(), max_width=Mm(32), max_height=Mm(9)):
            name = paragraph.add_run(self.brand.name)
            name.bold = True
            name.font.size = Pt(9)
            name.font.color.rgb = _rgb(self.brand.primary_color)
        _border(paragraph, "bottom", self.brand.light_color, size=6)

    def _footer(self, footer) -> None:
        brand = self.brand
        lines = [line.strip() for line in (brand.footer or "").splitlines() if line.strip()]
        first = footer.paragraphs[0]
        _border(first, "top", brand.accent_color, size=6)
        for index, line in enumerate(lines or [brand.name]):
            paragraph = first if index == 0 else footer.add_paragraph()
            paragraph.paragraph_format.space_after = Pt(0)
            run = paragraph.add_run(clean_text(line))
            run.font.size = Pt(7.5)
            run.font.color.rgb = _rgb(brand.secondary_color)
        pages = footer.add_paragraph()
        pages.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        pages.paragraph_format.space_before = Pt(2)
        for text, field in (("Seite ", "PAGE"), (" von ", "NUMPAGES")):
            run = pages.add_run(text)
            run.font.size = Pt(7.5)
            _field(pages, field)
        for run in pages.runs:
            run.font.size = Pt(7.5)
            run.font.color.rgb = _rgb(brand.secondary_color)

    def _logo(self, run, *, max_width, max_height) -> bool:
        data = logo_bytes(self.brand)
        if data is None:
            return False
        content, (width, height) = data
        if width * max_height >= height * max_width:
            run.add_picture(io.BytesIO(content), width=max_width)
        else:
            run.add_picture(io.BytesIO(content), height=max_height)
        return True

    # Content --------------------------------------------------------------------------------

    def title_block(self, document: dict) -> None:
        doc, brand = self.doc, self.brand
        if logo_bytes(brand) is not None:
            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.space_after = Pt(14)
            self._logo(paragraph.add_run(), max_width=Mm(55), max_height=Mm(18))
        doc.add_paragraph(clean_text(document["title"]), style="Title")
        if document.get("subtitle"):
            doc.add_paragraph(clean_text(document["subtitle"]), style="Subtitle")
        meta = " · ".join(x for x in (document.get("date", ""), brand.name) if x)
        paragraph = doc.add_paragraph()
        run = paragraph.add_run(meta)
        run.font.size = Pt(9)
        run.font.color.rgb = _rgb(brand.secondary_color)
        _border(paragraph, "bottom", brand.accent_color, size=12)
        paragraph.paragraph_format.space_after = Pt(14)

    def block(self, block: dict) -> None:
        kind = block["type"]
        if kind == "heading":
            self.runs(self.doc.add_paragraph(style=f"Heading {block['level']}"), block["text"])
        elif kind == "paragraph":
            self.runs(self.doc.add_paragraph(), block["text"])
        elif kind == "quote":
            paragraph = self.doc.add_paragraph(style="Quote")
            _border(paragraph, "left", self.brand.accent_color, size=18)
            self.runs(paragraph, block["text"])
        elif kind == "list":
            self.list(block)
        elif kind == "table":
            self.table(block)
        elif kind == "code":
            self.code(block["code"])
        elif kind == "page_break":
            self.doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)

    def list(self, block: dict) -> None:
        base = "List Number" if block["ordered"] else "List Bullet"
        num_id = None
        for item in block["items"]:
            # Second-level items are bullets: the model keeps one "ordered" per list.
            style = base if item["level"] == 0 else "List Bullet 2"
            paragraph = self.doc.add_paragraph(style=style)
            paragraph.paragraph_format.space_after = Pt(2)
            if block["ordered"] and item["level"] == 0:
                if num_id is None:
                    num_id = self._restart(paragraph, style)
                else:
                    self._number(paragraph, num_id)
            self.runs(paragraph, item["text"])

    def _restart(self, paragraph, style_name: str) -> str:
        """Every numbered list starts at 1: a new numbering instance on the style's list."""
        numbering = self.doc.part.numbering_part.element
        style = self.doc.styles[style_name].element
        num_pr = style.pPr.find(qn("w:numPr")) if style.pPr is not None else None
        if num_pr is None:
            return ""
        style_num = num_pr.find(qn("w:numId")).get(qn("w:val"))
        abstract = None
        for num in numbering.findall(qn("w:num")):
            if num.get(qn("w:numId")) == style_num:
                abstract = num.find(qn("w:abstractNumId")).get(qn("w:val"))
        if abstract is None:
            return ""
        ids = [int(n.get(qn("w:numId"))) for n in numbering.findall(qn("w:num"))]
        new_id = str(max(ids) + 1)
        num = OxmlElement("w:num")
        num.set(qn("w:numId"), new_id)
        abstract_ref = OxmlElement("w:abstractNumId")
        abstract_ref.set(qn("w:val"), abstract)
        num.append(abstract_ref)
        override = OxmlElement("w:lvlOverride")
        override.set(qn("w:ilvl"), "0")
        start = OxmlElement("w:startOverride")
        start.set(qn("w:val"), "1")
        override.append(start)
        num.append(override)
        numbering.append(num)
        self._number(paragraph, new_id)
        return new_id

    @staticmethod
    def _number(paragraph, num_id: str) -> None:
        if not num_id:
            return
        ppr = paragraph._p.get_or_add_pPr()
        num_pr = OxmlElement("w:numPr")
        level = OxmlElement("w:ilvl")
        level.set(qn("w:val"), "0")
        ident = OxmlElement("w:numId")
        ident.set(qn("w:val"), num_id)
        num_pr.append(level)
        num_pr.append(ident)
        ppr.append(num_pr)

    def table(self, block: dict) -> None:
        brand = self.brand
        columns = max([len(block["header"])] + [len(r) for r in block["rows"]] + [1])
        table = self.doc.add_table(rows=1 + len(block["rows"]), cols=columns)
        table.style = self.doc.styles["Table Grid"]
        table.alignment = WD_TABLE_ALIGNMENT.LEFT
        borders = table._tbl.tblPr.find(qn("w:tblBorders"))
        if borders is not None:
            for edge in borders:
                edge.set(qn("w:color"), _hex(brand.light_color))
        header_row = table.rows[0]
        flag = OxmlElement("w:tblHeader")
        header_row._tr.get_or_add_trPr().append(flag)
        for index in range(columns):
            cell = header_row.cells[index]
            _shade(cell, brand.primary_color)
            runs = block["header"][index] if index < len(block["header"]) else []
            self.runs(cell.paragraphs[0], runs, bold=True, color="#FFFFFF")
        for row_index, row in enumerate(block["rows"], start=1):
            cells = table.rows[row_index].cells
            for index in range(columns):
                if row_index % 2 == 0:
                    _shade(cells[index], brand.light_color)
                self.runs(cells[index].paragraphs[0], row[index] if index < len(row) else [])
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_after = Pt(1)
                    for run in paragraph.runs:
                        run.font.size = Pt(9.5)
        self.doc.add_paragraph().paragraph_format.space_after = Pt(2)

    def code(self, code: str) -> None:
        for line in clean_text(code).split("\n") or [""]:
            paragraph = self.doc.add_paragraph()
            paragraph.paragraph_format.space_after = Pt(0)
            paragraph.paragraph_format.line_spacing = 1.0
            run = paragraph.add_run(line or " ")
            _fonts(run._r, CODE_FONT)
            run.font.size = Pt(9)

    # Letters (DIN 5008, form B) -----------------------------------------------------------

    def letter_setup(self, subject: str) -> None:
        """Body starts at the address field (45 mm); the letterhead sits in the first page's
        header, later pages get the small header with the subject."""
        self.setup(subject)
        section = self.doc.sections[0]
        section.top_margin = Mm(45)
        section.bottom_margin = Mm(25)
        self._letterhead(section.first_page_header)

    def _letterhead(self, header) -> None:
        brand = self.brand
        table = header.add_table(rows=1, cols=2, width=_TEXT_WIDTH)
        left, right = table.rows[0].cells
        left.width, right.width = Mm(95), _TEXT_WIDTH - Mm(95)
        paragraph = left.paragraphs[0]
        if not self._logo(paragraph.add_run(), max_width=Mm(60), max_height=Mm(16)):
            run = paragraph.add_run(brand.name)
            _fonts(run._r, brand.heading_font)
            run.font.size = Pt(16)
            run.bold = True
            run.font.color.rgb = _rgb(brand.primary_color)
        lines = [line.strip() for line in (brand.sender or "").splitlines() if line.strip()]
        for index, line in enumerate(lines):
            paragraph = right.paragraphs[0] if index == 0 else right.add_paragraph()
            paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            paragraph.paragraph_format.space_after = Pt(0)
            run = paragraph.add_run(clean_text(line))
            run.font.size = Pt(8)
            run.bold = index == 0 or None
            run.font.color.rgb = _rgb(brand.primary_color if index == 0 else brand.secondary_color)
        rule = header.paragraphs[0]
        rule.paragraph_format.space_after = Pt(0)
        header._element.append(rule._p)  # the accent line under the letterhead
        _border(rule, "bottom", brand.accent_color, size=8)

    def letter_head(self, document: dict) -> None:
        brand = self.brand
        table = self.doc.add_table(rows=1, cols=2)
        table.alignment = WD_TABLE_ALIGNMENT.LEFT
        row = table.rows[0]
        row.height, row.height_rule = Mm(45), WD_ROW_HEIGHT_RULE.EXACTLY
        address, info = row.cells
        address.width, info.width = Mm(85), _TEXT_WIDTH - Mm(85)
        lines = [line.strip() for line in (brand.sender or "").splitlines() if line.strip()]
        back = address.paragraphs[0]
        back.paragraph_format.space_after = Pt(6)
        run = back.add_run(clean_text(" · ".join(lines[:3]) or brand.name))
        run.font.size = Pt(7)
        run.font.color.rgb = _rgb(brand.secondary_color)
        for index, line in enumerate(document.get("recipient") or []):
            paragraph = address.add_paragraph()
            paragraph.paragraph_format.space_after = Pt(0)
            out = paragraph.add_run(clean_text(line))
            out.bold = index == 0 or None
        label = info.paragraphs[0]
        label.paragraph_format.space_before = Pt(18)
        label.paragraph_format.space_after = Pt(0)
        label.paragraph_format.left_indent = Mm(10)
        run = label.add_run("Datum")
        run.font.size = Pt(8)
        run.font.color.rgb = _rgb(brand.secondary_color)
        value = info.add_paragraph(clean_text(document.get("date", "")))
        value.paragraph_format.left_indent = Mm(10)
        subject = self.doc.add_paragraph()
        subject.paragraph_format.space_before = Mm(8)
        subject.paragraph_format.space_after = Pt(14)
        run = subject.add_run(clean_text(document["title"]))
        run.bold = True
        run.font.size = Pt(11.5)
        run.font.color.rgb = _rgb(brand.primary_color)

    def signature(self, document: dict) -> None:
        name = document.get("signature") or signature_of(self.brand)
        paragraph = self.doc.add_paragraph(clean_text(name))
        paragraph.paragraph_format.space_before = Mm(14)
        paragraph.paragraph_format.keep_together = True

    def bytes(self) -> bytes:
        buffer = io.BytesIO()
        self.doc.save(buffer)
        return buffer.getvalue()


_logo_cache: dict[int, tuple[bytes, tuple[int, int]] | None] = {}


def logo_bytes(brand) -> tuple[bytes, tuple[int, int]] | None:
    """The brand's logo (PNG or JPEG) and its pixel size, or None if it has none or it cannot
    be read; a broken logo never stops a document."""
    if not brand.logo_id:
        return None
    if brand.logo_id in _logo_cache:
        return _logo_cache[brand.logo_id]
    result = None
    try:
        from PIL import Image

        with brand.logo.file.open("rb") as handle:
            content = handle.read()
        with Image.open(io.BytesIO(content)) as image:
            if image.format in LOGO_TYPES:
                result = (content, image.size)
    except Exception:  # noqa: BLE001 - storage or image errors only cost the logo
        logger.warning("Logo of brand %s unreadable", brand.pk, exc_info=True)
    if len(_logo_cache) > 32:
        _logo_cache.clear()
    _logo_cache[brand.logo_id] = result
    return result


def signature_of(brand) -> str:
    """The typed name under a letter: the brand's own, else its sender's first line."""
    if brand.signature.strip():
        return brand.signature.strip()
    lines = [line.strip() for line in (brand.sender or "").splitlines() if line.strip()]
    return lines[0] if lines else brand.name


def render(document: dict, brand) -> bytes:
    """The .docx for a checked document in the given brand."""
    validate(document)
    writer = _Writer(brand)
    if document["kind"] == "brief":
        writer.letter_setup(clean_text(document["title"]))
        writer.letter_head(document)
    else:
        writer.setup(clean_text(document["title"]))
        writer.title_block(document)
    for block in document["blocks"]:
        writer.block(block)
    if document["kind"] == "brief":
        writer.signature(document)
    return writer.bytes()
