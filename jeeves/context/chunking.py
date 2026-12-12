"""Split text into chunks along paragraphs; markdown tables and headings stay together."""

from __future__ import annotations

import re

TARGET_CHARS = 1500
MAX_CHARS = 2500
OVERLAP_CHARS = 200


def _blocks(text: str) -> list[str]:
    """Paragraphs, with consecutive table rows (``|``) kept as one block."""
    blocks, current, in_table = [], [], False
    for line in text.replace("\r\n", "\n").split("\n"):
        is_table = line.lstrip().startswith("|")
        if not line.strip():
            if current and not in_table:
                blocks.append("\n".join(current))
                current = []
            continue
        if current and is_table != in_table:
            blocks.append("\n".join(current))
            current = []
        current.append(line)
        in_table = is_table
    if current:
        blocks.append("\n".join(current))
    return [b.strip() for b in blocks if b.strip()]


def _split_long(block: str) -> list[str]:
    if len(block) <= MAX_CHARS:
        return [block]
    sentences = re.split(r"(?<=[.!?])\s+|\n", block)
    parts, current = [], ""
    for sentence in sentences:
        while len(sentence) > MAX_CHARS:
            parts.append(sentence[:MAX_CHARS])
            sentence = sentence[MAX_CHARS:]
        if current and len(current) + len(sentence) + 1 > TARGET_CHARS:
            parts.append(current)
            current = ""
        current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return parts


def chunk_text(text: str) -> list[str]:
    """Return chunks of roughly ``TARGET_CHARS``; the start of each repeats the end of the
    previous one (``OVERLAP_CHARS``) so a passage cut at a boundary is still found."""
    pieces = [p for block in _blocks(text) for p in _split_long(block)]
    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + len(piece) + 2 > TARGET_CHARS:
            chunks.append(current)
            tail = current[-OVERLAP_CHARS:]
            tail = tail[tail.find(" ") + 1 :] if " " in tail else tail
            fits = len(tail) + len(piece) + 2 <= MAX_CHARS
            table = piece.lstrip().startswith("|")
            current = f"{tail}\n\n{piece}" if fits and not table else piece
        else:
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        chunks.append(current)
    return chunks
