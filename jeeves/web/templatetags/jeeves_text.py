"""Display helpers for model-written text.

``markdown`` renders the small Markdown subset skills write (headings, paragraphs, lists,
fenced code, inline code, bold) as HTML. Everything is escaped first, so model output can never
inject markup; links stay plain text (a model-written URL is shown, not made clickable).
No third-party Markdown package: the subset is small and escaping first keeps it safe.

``mail_html`` shows the HTML body of a mail action (ADR 0073), sanitized by
``jeeves.connections.mail_html`` right here, whatever was stored.
"""

from __future__ import annotations

import json
import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

from jeeves.connections import mail_html

register = template.Library()


@register.filter(name="mail_html")
def mail_html_filter(value) -> str:
    return mark_safe(mail_html.sanitize(value))  # sanitized by the allow-list above


_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")

LABELS = {
    "title": "Titel",
    "description": "Beschreibung",
    "product": "Produkt",
    "summary": "Zusammenfassung",
    "body": "Text",
}


def _inline(text: str) -> str:
    text = escape(text)
    text = _CODE.sub(r"<code>\1</code>", text)
    return _BOLD.sub(r"<strong>\1</strong>", text)


def render_markdown(text: str) -> str:
    html: list[str] = []
    paragraph: list[str] = []
    list_tag = ""
    code: list[str] | None = None

    def flush_paragraph():
        if paragraph:
            html.append("<p>" + "<br>".join(_inline(p) for p in paragraph) + "</p>")
            paragraph.clear()

    def close_list():
        nonlocal list_tag
        if list_tag:
            html.append(f"</{list_tag}>")
            list_tag = ""

    for line in str(text).splitlines():
        if code is not None:
            if line.strip().startswith("```"):
                html.append("<pre>" + escape("\n".join(code)) + "</pre>")
                code = None
            else:
                code.append(line)
            continue
        if line.strip().startswith("```"):
            flush_paragraph()
            close_list()
            code = []
            continue
        if not line.strip():
            flush_paragraph()
            close_list()
            continue
        heading = _HEADING.match(line)
        if heading:
            flush_paragraph()
            close_list()
            level = min(len(heading.group(1)) + 2, 6)  # card titles are h2
            html.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            continue
        bullet, numbered = _BULLET.match(line), _NUMBERED.match(line)
        if bullet or numbered:
            flush_paragraph()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                close_list()
                html.append(f"<{tag}>")
                list_tag = tag
            html.append(f"<li>{_inline((bullet or numbered).group(1))}</li>")
            continue
        close_list()
        paragraph.append(line)
    if code is not None:
        html.append("<pre>" + escape("\n".join(code)) + "</pre>")
    flush_paragraph()
    close_list()
    return "\n".join(html)


@register.filter
def markdown(text) -> str:
    return mark_safe(render_markdown(text or ""))  # noqa: S308 - escaped above


@register.filter
def result_fields(result) -> list[dict]:
    """A skill result as display rows: label, value and whether it is long text."""
    if not isinstance(result, dict):
        return []
    rows = []
    for key, value in result.items():
        text = value if isinstance(value, str) else None
        rows.append(
            {
                "label": LABELS.get(key, key),
                "value": text
                if text is not None
                else json.dumps(value, ensure_ascii=False, indent=2),
                "long": text is not None and ("\n" in text or len(text) > 160),
                "is_text": text is not None,
            }
        )
    return rows


@register.filter
def kind_label(kind) -> str:
    """German label of a context source kind (``mail`` → "Mail")."""
    from jeeves.web.forms import KIND_LABELS

    return str(KIND_LABELS.get(kind, kind))
