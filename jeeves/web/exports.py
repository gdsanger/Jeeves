"""Download a web research report as TXT, Markdown, HTML or PDF (ADR 0087).

All four are built from the same Markdown (``web_research.markdown``) by code. The report is
model text: HTML goes through ``render_markdown``, which escapes first, and PDF paragraphs are
escaped before ReportLab reads its own small markup. Links stay plain text everywhere.
"""

from __future__ import annotations

import io
import re
from html import escape

from django.utils.text import slugify

from jeeves.web.templatetags.jeeves_text import render_markdown

FORMATS = {
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "pdf": "application/pdf",
}

_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"(?<![\w*])_(.+?)_(?![\w*])")
_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*•]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*(\d+)[.)]\s+(.*)$")


def filename(title: str, fmt: str) -> str:
    return f"{slugify(title)[:60] or 'recherche'}.{fmt}"


def as_text(markdown: str) -> str:
    """Plain text: Markdown marks removed, structure kept by blank lines and dashes."""
    lines = []
    for line in markdown.splitlines():
        heading = _HEADING.match(line)
        if heading:
            text = heading.group(2).strip()
            lines += [text, ("=" if len(heading.group(1)) == 1 else "-") * len(text)]
            continue
        line = _BOLD.sub(r"\1", line)
        line = _ITALIC.sub(r"\1", line)
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def as_html(title: str, markdown: str) -> str:
    body = render_markdown(markdown)
    return (
        '<!DOCTYPE html>\n<html lang="de"><head><meta charset="utf-8">'
        f"<title>{escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:46rem;margin:2rem auto;"
        "padding:0 1rem;line-height:1.55;color:#222}h1,h2,h3{line-height:1.25}"
        "code{background:#f3f3f3;padding:0 .2em}</style></head>\n"
        f"<body>\n{body}\n</body></html>\n"
    )


def _pdf_safe(text: str) -> str:
    """Characters the PDF base fonts (WinAnsi) cannot show become a close stand-in."""
    out = []
    for char in text:
        try:
            char.encode("cp1252")
        except UnicodeEncodeError:
            char = {"→": "->", "←": "<-", "✓": "x", "−": "-"}.get(char, "?")
        out.append(char)
    return "".join(out)


def _inline(text: str) -> str:
    text = escape(_pdf_safe(text), quote=False)
    text = _BOLD.sub(r"<b>\1</b>", text)
    return _ITALIC.sub(r"<i>\1</i>", text)


def as_pdf(title: str, markdown: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    styles = getSampleStyleSheet()
    body, levels = styles["BodyText"], {1: styles["Title"], 2: styles["Heading2"]}
    flow, paragraph, items, numbered = [], [], [], False

    def flush_paragraph():
        if paragraph:
            flow.append(Paragraph(_inline(" ".join(paragraph)), body))
            paragraph.clear()

    def flush_list():
        nonlocal items
        if items:
            flow.append(
                ListFlowable(
                    [ListItem(Paragraph(_inline(i), body)) for i in items],
                    bulletType="1" if numbered else "bullet",
                    leftIndent=12,
                )
            )
            items = []

    for line in markdown.splitlines():
        heading, bullet, number = _HEADING.match(line), _BULLET.match(line), _NUMBERED.match(line)
        if heading:
            flush_paragraph()
            flush_list()
            style = levels.get(len(heading.group(1)), styles["Heading3"])
            flow.append(Paragraph(_inline(heading.group(2).strip()), style))
        elif bullet or number:
            flush_paragraph()
            if items and numbered != bool(number):
                flush_list()
            numbered = bool(number)
            items.append((bullet or number).groups()[-1])
        elif not line.strip():
            flush_paragraph()
            flush_list()
            flow.append(Spacer(1, 2 * mm))
        else:
            flush_list()
            paragraph.append(line.strip())
    flush_paragraph()
    flush_list()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        title=_pdf_safe(title),
        author="Jeeves",
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )
    doc.build(flow)
    return buffer.getvalue()


def render(fmt: str, title: str, markdown: str) -> bytes:
    if fmt == "md":
        return markdown.encode()
    if fmt == "txt":
        return as_text(markdown).encode()
    if fmt == "html":
        return as_html(title, markdown).encode()
    if fmt == "pdf":
        return as_pdf(title, markdown)
    raise ValueError(fmt)
