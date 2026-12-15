"""HTML to the document model, by code and without a model (ADR 0090).

Reads structure only: headings, paragraphs, lists (two levels), tables, block quotes,
preformatted text and inline bold, italic, code and ``https://`` links. Scripts, styles, forms,
images and every attribute other than a link target are ignored; nothing of the HTML is ever
written into the file as HTML.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from .model import MAX_TABLE_COLUMNS, MAX_TABLE_ROWS, clean_text, safe_url

_SKIP = {
    "script",
    "style",
    "head",
    "noscript",
    "template",
    "svg",
    "math",
    "iframe",
    "object",
    "select",
    "textarea",
    "button",
}
_BREAKS = {
    "p",
    "div",
    "section",
    "article",
    "header",
    "footer",
    "main",
    "aside",
    "nav",
    "figure",
    "figcaption",
    "address",
    "dl",
    "dt",
    "dd",
    "form",
    "fieldset",
    "center",
}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 4, "h6": 4}
_SPACE = re.compile(r"\s+")


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict] = []
        self.runs: list[dict] = []
        self.kind: tuple = ("paragraph",)
        self.skip = 0
        self.bold = self.italic = self.code = 0
        self.links: list[str] = []
        self.lists: list[dict] = []
        self.list_block: dict | None = None
        self.table: dict | None = None
        self.cell: list[dict] | None = None
        self.pre: list[str] | None = None
        self.title = ""
        self._in_title = False

    # Inline ------------------------------------------------------------------------------

    def _target(self) -> list[dict]:
        if self.cell is not None:
            return self.cell
        return self.runs

    def _add(self, text: str) -> None:
        if not text:
            return
        marks = {}
        if self.bold:
            marks["bold"] = True
        if self.italic:
            marks["italic"] = True
        if self.code:
            marks["code"] = True
        if self.links and self.links[-1]:
            marks["url"] = self.links[-1]
        target = self._target()
        if target and {k: v for k, v in target[-1].items() if k != "text"} == marks:
            target[-1]["text"] += text
        else:
            target.append({"text": text, **marks})

    # Blocks ------------------------------------------------------------------------------

    @staticmethod
    def _trim(runs: list[dict]) -> list[dict]:
        runs = [dict(r) for r in runs if r["text"]]
        if runs:
            runs[0]["text"] = runs[0]["text"].lstrip()
            runs[-1]["text"] = runs[-1]["text"].rstrip()
        return [r for r in runs if r["text"]]

    def _flush(self) -> None:
        runs = self._trim(self.runs)
        self.runs = []
        if not runs:
            return
        if self.lists:
            depth = min(len(self.lists) - 1, 1)
            self.list_block["items"].append({"level": depth, "text": runs})
        elif self.kind[0] == "heading":
            self.blocks.append({"type": "heading", "level": self.kind[1], "text": runs})
        elif self.kind[0] == "quote":
            self.blocks.append({"type": "quote", "text": runs})
        else:
            self.blocks.append({"type": "paragraph", "text": runs})

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
            return
        if tag in _SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if self.pre is not None:
            if tag == "br":
                self.pre.append("\n")
        elif tag in _HEADINGS:
            self._flush()
            self.kind = ("heading", _HEADINGS[tag])
        elif tag == "blockquote":
            self._flush()
            self.kind = ("quote",)
        elif tag in ("ul", "ol"):
            self._flush()
            if not self.lists:
                self.list_block = {"type": "list", "ordered": tag == "ol", "items": []}
            self.lists.append({"ordered": tag == "ol"})
        elif tag == "li":
            self._flush()
        elif tag == "table":
            self._flush()
            self.table = {"rows": [], "header": None}
        elif tag == "tr" and self.table is not None:
            self.table["rows"].append([])
        elif tag in ("td", "th") and self.table is not None:
            if not self.table["rows"]:
                self.table["rows"].append([])
            if tag == "th" and len(self.table["rows"]) == 1:
                self.table["header"] = True
            self.cell = []
        elif tag == "pre":
            self._flush()
            self.pre = []
        elif tag == "br":
            self._add("\n" if self.cell is None else " ")
        elif tag in ("b", "strong"):
            self.bold += 1
        elif tag in ("i", "em"):
            self.italic += 1
        elif tag in ("code", "kbd", "samp", "tt"):
            self.code += 1
        elif tag == "a":
            self.links.append(safe_url(dict(attrs).get("href") or ""))
        elif tag in _BREAKS or tag == "hr":
            if self.cell is None:
                self._flush()

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
            return
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "pre" and self.pre is not None:
            self.blocks.append({"type": "code", "code": clean_text("".join(self.pre)).strip("\n")})
            self.pre = None
        elif self.pre is not None:
            return
        elif tag in _HEADINGS or tag == "blockquote":
            self._flush()
            self.kind = ("paragraph",)
        elif tag in ("ul", "ol") and self.lists:
            self._flush()
            self.lists.pop()
            if not self.lists and self.list_block:
                if self.list_block["items"]:
                    self.blocks.append(self.list_block)
                self.list_block = None
        elif tag == "li":
            self._flush()
        elif tag in ("td", "th") and self.cell is not None and self.table is not None:
            self.table["rows"][-1].append(self._trim(self.cell))
            self.cell = None
        elif tag == "table" and self.table is not None:
            self._table()
        elif tag in ("b", "strong"):
            self.bold = max(0, self.bold - 1)
        elif tag in ("i", "em"):
            self.italic = max(0, self.italic - 1)
        elif tag in ("code", "kbd", "samp", "tt"):
            self.code = max(0, self.code - 1)
        elif tag == "a" and self.links:
            self.links.pop()
        elif tag in _BREAKS and self.cell is None:
            self._flush()

    def _table(self) -> None:
        rows = [r for r in self.table["rows"] if r]
        self.table = None
        if not rows:
            return
        width = max(len(r) for r in rows)
        rows = [r + [[]] * (width - len(r)) for r in rows]
        header, body = rows[0], rows[1:]
        if width > MAX_TABLE_COLUMNS or len(body) > MAX_TABLE_ROWS:
            text = "\n".join(" | ".join("".join(x["text"] for x in c) for c in r) for r in rows)
            self.blocks.append({"type": "code", "code": text})
        else:
            self.blocks.append({"type": "table", "header": header, "rows": body})

    def handle_data(self, data):
        if self._in_title:
            self.title += clean_text(data)
            return
        if self.skip:
            return
        if self.pre is not None:
            self.pre.append(data)
            return
        text = _SPACE.sub(" ", clean_text(data))
        if self.table is not None and self.cell is None:
            return  # whitespace between cells
        self._add(text)

    def close(self):
        super().close()
        self._flush()
        if self.list_block and self.list_block["items"]:
            self.blocks.append(self.list_block)
        if self.table is not None:
            self._table()


def blocks(html: str) -> tuple[list[dict], str]:
    """The blocks of an HTML text and its ``<title>`` (empty if none)."""
    reader = _Reader()
    reader.feed(html or "")
    reader.close()
    return reader.blocks, _SPACE.sub(" ", reader.title).strip()
