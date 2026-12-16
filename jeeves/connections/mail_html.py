"""HTML bodies of outgoing mail (ADR 0073).

A person may edit the body of a mail action (reply, reply draft, forward, new draft) in the app's
HTML editor before approving it. The edited HTML is stored in the action's ``html`` argument and
is exactly what Graph receives, after the mailbox's signature. Everything here is code, never a
model:

- ``sanitize`` keeps a small allow-list of formatting tags (paragraphs, line breaks, bold,
  italic, underline, lists, quotes, links with http/https/mailto). Scripts, styles, event
  handlers, images and every other attribute are dropped. It runs when the edit is saved, again
  right before sending and again when the app shows the body, so no path depends on another.
- ``from_text`` turns plain text (what a skill writes) into the same HTML Graph got before the
  editor existed: escaped, each line break a ``<br>`` (2026-12-14, PR 65).
- ``to_text`` is the plain version that stays in the action's ``text`` argument, for the list
  views, search and the fingerprint's readability.
- ``signature`` turns the mailbox's signature into the HTML appended after the body. A person
  types it in the app, never a model. Plain text is escaped as before; a signature written as
  HTML (as Outlook signatures are) is kept as HTML, through a wider allow-list than the body's:
  layout tables, spans and inline styles limited to text and box properties. Images, scripts,
  forms, classes and ids are still dropped (2026-12-16).
"""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser

import nh3

TAGS = {
    "p",
    "br",
    "div",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "ul",
    "ol",
    "li",
    "blockquote",
    "h3",
    "h4",
    "a",
}
ATTRIBUTES = {"a": {"href"}}
URL_SCHEMES = {"http", "https", "mailto"}
HTML_MAX_CHARS = 100_000


def sanitize(value: str) -> str:
    """Allow-listed formatting only; links open nothing but http, https and mailto."""
    cleaned = nh3.clean(
        str(value or ""),
        tags=TAGS,
        attributes=ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
    )
    return cleaned.strip()


SIGNATURE_TAGS = TAGS | {"table", "tbody", "thead", "tr", "td", "th", "span", "font", "hr"}
_TABLE_ATTRIBUTES = {"style", "width", "height", "align", "valign", "bgcolor"}
SIGNATURE_ATTRIBUTES = {
    "a": {"href", "style"},
    "table": _TABLE_ATTRIBUTES | {"role", "cellpadding", "cellspacing", "border"},
    "td": _TABLE_ATTRIBUTES | {"colspan", "rowspan"},
    "th": _TABLE_ATTRIBUTES | {"colspan", "rowspan"},
    "tr": {"style", "valign", "align", "bgcolor"},
    "font": {"color", "face", "size"},
    **{tag: {"style"} for tag in ("p", "div", "span", "strong", "b", "em", "i", "u", "hr")},
}
SIGNATURE_STYLES = {
    "background-color",
    "border",
    "border-bottom",
    "border-collapse",
    "border-left",
    "border-right",
    "border-top",
    "color",
    "display",
    "font-family",
    "font-size",
    "font-style",
    "font-weight",
    "height",
    "letter-spacing",
    "line-height",
    "margin",
    "margin-bottom",
    "margin-left",
    "margin-right",
    "margin-top",
    "mso-line-height-rule",
    "padding",
    "padding-bottom",
    "padding-left",
    "padding-right",
    "padding-top",
    "text-align",
    "text-decoration",
    "vertical-align",
    "white-space",
    "width",
}
# A signature counts as HTML only if it holds a real tag; "Name <name@example.com>" stays text.
_SIGNATURE_TAG = re.compile(
    r"</?(?:" + "|".join(sorted(SIGNATURE_TAGS)) + r")(?=[\s/>])", re.IGNORECASE
)


def is_html(value: str) -> bool:
    return bool(_SIGNATURE_TAG.search(str(value or "")))


def signature(value: str) -> str:
    """The mailbox's signature as HTML: kept as HTML if it is written as HTML (wider allow-list,
    see the module docstring), else escaped plain text with ``<br>`` line breaks."""
    value = str(value or "").strip()
    if not value:
        return ""
    if not is_html(value):
        return from_text(value)
    cleaned = nh3.clean(
        value,
        tags=SIGNATURE_TAGS,
        attributes=SIGNATURE_ATTRIBUTES,
        url_schemes=URL_SCHEMES,
        link_rel="noopener noreferrer",
        strip_comments=True,
        filter_style_properties=SIGNATURE_STYLES,
    )
    return cleaned.strip()


def from_text(text: str) -> str:
    """Plain text as HTML: escaped, line breaks kept as ``<br>``."""
    return html_lib.escape(str(text or "")).replace("\r\n", "\n").replace("\n", "<br>\n")


class _Text(HTMLParser):
    BLOCKS = {"p", "div", "li", "blockquote", "h3", "h4", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCKS:
            self.parts.append("\n\n" if tag in {"p", "blockquote"} else "\n")
            if tag == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in self.BLOCKS:
            self.parts.append("\n\n" if tag in {"p", "blockquote"} else "\n")

    def handle_data(self, data):
        self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts).replace("\xa0", " ")
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def to_text(value: str) -> str:
    parser = _Text()
    parser.feed(str(value or ""))
    parser.close()
    return parser.text()


def body(arguments: dict, text_key: str) -> str:
    """The HTML Graph receives for an action: the person's edited HTML if there is one, else the
    skill's plain text. Sanitized here too, whoever built the arguments."""
    edited = arguments.get("html")
    if isinstance(edited, str) and edited.strip():
        return sanitize(edited)
    return from_text(str(arguments.get(text_key) or "").strip())
