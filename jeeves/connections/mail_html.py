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
