"""Markdown to the document model, by code and without a model (ADR 0089).

Covers what Jeeves' own texts use: ATX headings, paragraphs, bullet and numbered lists (two
levels), pipe tables, block quotes, fenced code, rules (dropped) and inline bold, italic, code
and links. Anything else stays as text. Raw HTML is never interpreted, it is text too.
"""

from __future__ import annotations

import re

from .model import MAX_TABLE_COLUMNS, MAX_TABLE_ROWS, VERSION, clean_text, safe_url, validate

_LIST_MAX = 500

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_ITEM = re.compile(r"^(\s*)(?:([-*+•])|(\d{1,3})[.)])\s+(.*)$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<link>\[(?P<label>[^\]\n]+)\]\((?P<url>[^)\s]+)\))"
    r"|(?P<bold>\*\*(?P<b1>[^*\n]+?)\*\*|__(?P<b2>[^_\n]+?)__)"
    r"|(?P<italic>(?<![\w*])\*(?P<i1>[^*\n]+?)\*(?![\w*])|(?<![\w_])_(?P<i2>[^_\n]+?)_(?![\w_]))"
)
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>])")


def _unescape(text: str) -> str:
    return _ESCAPE.sub(r"\1", text)


def inline(text: str) -> list[dict]:
    """One line of Markdown as runs; marks that do not close stay as text."""
    text = clean_text(text)
    runs: list[dict] = []

    def add(value: str, **marks):
        if not value:
            return
        marks = {k: v for k, v in marks.items() if v}
        if runs and {k: v for k, v in runs[-1].items() if k != "text"} == marks:
            runs[-1]["text"] += value
        else:
            runs.append({"text": value, **marks})

    position = 0
    for match in _INLINE.finditer(text):
        add(_unescape(text[position : match.start()]))
        if match.group("code"):
            add(match.group("code")[1:-1], code=True)
        elif match.group("link"):
            label, url = _unescape(match.group("label")), safe_url(match.group("url"))
            if url and url != label:
                add(label, url=url)
            else:
                add(label if not match.group("url") else f"{label} ({match.group('url')})")
        elif match.group("bold"):
            add(_unescape(match.group("b1") or match.group("b2")), bold=True)
        else:
            add(_unescape(match.group("i1") or match.group("i2")), italic=True)
        position = match.end()
    add(_unescape(text[position:]))
    return runs


def _cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [cell.strip().replace("\\|", "|") for cell in cells]


def _is_table_start(lines: list[str], index: int) -> bool:
    return (
        "|" in lines[index]
        and index + 1 < len(lines)
        and bool(_TABLE_SEPARATOR.match(lines[index + 1]))
        and "|" in lines[index + 1]
    )


def blocks(markdown: str) -> list[dict]:
    lines = clean_text(markdown or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[dict] = []
    paragraph: list[str] = []
    quote: list[str] = []
    items: list[dict] = []
    ordered = False

    def flush():
        nonlocal items
        if paragraph:
            out.append({"type": "paragraph", "text": inline(" ".join(paragraph))})
            paragraph.clear()
        if quote:
            out.append({"type": "quote", "text": inline(" ".join(quote))})
            quote.clear()
        for start in range(0, len(items), _LIST_MAX):
            out.append(
                {"type": "list", "ordered": ordered, "items": items[start : start + _LIST_MAX]}
            )
        items = []

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if _FENCE.match(line):
            flush()
            fence = _FENCE.match(line).group(1)
            code = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith(fence):
                code.append(lines[index])
                index += 1
            out.append({"type": "code", "code": "\n".join(code)})
            index += 1
            continue
        if _is_table_start(lines, index):
            flush()
            header = _cells(line)
            raw = [line, lines[index + 1]]
            index += 2
            rows = []
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                raw.append(lines[index])
                cells = _cells(lines[index])
                cells = (cells + [""] * len(header))[: len(header)]
                rows.append([inline(c) for c in cells])
                index += 1
            if len(header) > MAX_TABLE_COLUMNS or len(rows) > MAX_TABLE_ROWS:
                # Too big for a table in the document: kept whole as text, never cut.
                out.append({"type": "code", "code": "\n".join(raw)})
            else:
                out.append({"type": "table", "header": [inline(c) for c in header], "rows": rows})
            continue
        heading = _HEADING.match(line)
        item = _ITEM.match(line)
        if not stripped:
            flush()
        elif heading:
            flush()
            out.append(
                {
                    "type": "heading",
                    "level": len(heading.group(1)),
                    "text": inline(heading.group(2)),
                }
            )
        elif _RULE.match(line):
            flush()
        elif stripped.startswith(">"):
            if paragraph or items:
                flush()
            quote.append(stripped.lstrip(">").strip())
        elif item:
            if paragraph or quote:
                flush()
            is_ordered = item.group(3) is not None
            level = 1 if len(item.group(1).expandtabs(4)) >= 2 and items else 0
            if items and level == 0 and is_ordered != ordered:
                flush()
            if not items:
                ordered = is_ordered
            items.append({"level": level, "text": inline(item.group(4))})
        elif items and line[:1] in (" ", "\t"):
            items[-1]["text"] = inline(_text_of(items[-1]["text"]) + " " + stripped)
        else:
            if items or quote:
                flush()
            paragraph.append(stripped)
        index += 1
    flush()
    return out


def _text_of(runs: list[dict]) -> str:
    """Runs back to Markdown, so a continuation line can be parsed together with its item."""
    parts = []
    for run in runs:
        text = run["text"]
        if run.get("code"):
            text = f"`{text}`"
        elif run.get("url"):
            text = f"[{text}]({run['url']})"
        elif run.get("bold"):
            text = f"**{text}**"
        elif run.get("italic"):
            text = f"*{text}*"
        parts.append(text)
    return "".join(parts)


def plain_blocks(text: str) -> list[dict]:
    """Plain text: one paragraph per blank-line separated part, line breaks kept."""
    text = clean_text(text or "").replace("\r\n", "\n").replace("\r", "\n")
    parts = [p.strip("\n") for p in re.split(r"\n\s*\n", text)]
    return [{"type": "paragraph", "text": [{"text": p}]} for p in parts if p.strip()]


def assemble(
    content: list[dict], *, title: str, subtitle: str = "", date: str = "", kind: str = "bericht"
) -> dict:
    """A whole document from blocks: the first heading equal to the title is dropped (it is on
    the title block already) and heading levels are moved up so the highest one becomes 1."""
    if content and content[0]["type"] == "heading":
        first = "".join(r["text"] for r in content[0]["text"]).strip()
        if first == title.strip():
            content = content[1:]
    levels = [b["level"] for b in content if b["type"] == "heading"]
    shift = (min(levels) - 1) if levels else 0
    for block in content:
        if block["type"] == "heading":
            block["level"] = max(1, min(3, block["level"] - shift))
    result = {
        "version": VERSION,
        "kind": kind,
        "title": clean_text(title).strip()[:300] or "Dokument",
        "blocks": content,
    }
    if subtitle.strip():
        result["subtitle"] = clean_text(subtitle).strip()[:600]
    if date:
        result["date"] = date
    return validate(result)


def document(markdown: str, *, title: str, subtitle: str = "", date: str = "") -> dict:
    return assemble(blocks(markdown), title=title, subtitle=subtitle, date=date)
