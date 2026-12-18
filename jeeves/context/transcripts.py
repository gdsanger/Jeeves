"""Text of meeting transcripts (WebVTT, ``.vtt``) and Word files (``.docx``) (ADR 0103).

A transcript a meeting tool exports (Teams offers ``.vtt`` and ``.docx``) is read by code,
without a model:

- **WebVTT**: the cues' timings, ids, notes and styling are dropped; each cue's speaker
  (``<v Name>``) and text are kept. Consecutive cues of the same speaker become one line
  ``[mm:ss] Name: text``, so an hour of talk fits a skill's ``<file>`` section instead of
  drowning in timestamps. A cue without a speaker keeps the previous line's speaker only if it
  directly follows it; otherwise it stands alone without a name.
- **Word**: paragraphs in document order, headings marked with ``#``, list paragraphs with
  ``-``, each table row as cells joined by `` | ``. Headers, footers, comments, embedded
  objects and fields' codes are not read.

The file is untrusted input. A Word file is a zip archive: its parts' unpacked size is checked
before anything is parsed (``MAX_UNPACKED``), so a small file cannot unpack into gigabytes.
The text is cut at ``MAX_CHARS`` characters, and the cut is stated in the text.
"""

from __future__ import annotations

import html
import io
import re
import zipfile

MAX_CHARS = 400_000
MAX_UNPACKED = 60 * 1024 * 1024

VTT_TYPES = {"text/vtt"}
VTT_SUFFIXES = (".vtt",)
DOCX_TYPES = {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
DOCX_SUFFIXES = (".docx",)

CUT_NOTE = "\n\n[Gekürzt: die Datei ist länger, der Rest wurde nicht gelesen.]"

_TIMING = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})[.,]\d{1,3}\s+-->")
_VOICE = re.compile(r"<v(?:\.[^\s>]*)?\s+([^>]*)>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")


class TranscriptError(Exception):
    """The file claims to be a transcript or Word file but cannot be read as one."""


def kind(content_type: str, filename: str) -> str:
    """``vtt``, ``docx`` or ``""``. The name decides before the type, because browsers often
    send these files as ``application/octet-stream`` or ``text/plain``."""
    name = (filename or "").lower()
    content_type = (content_type or "").split(";")[0].strip().lower()
    if name.endswith(VTT_SUFFIXES):
        return "vtt"
    if name.endswith(DOCX_SUFFIXES):
        return "docx"
    if content_type in VTT_TYPES:
        return "vtt"
    if content_type in DOCX_TYPES:
        return "docx"
    return ""


def extract(data: bytes, file_kind: str) -> str:
    if file_kind == "vtt":
        return _cut(vtt_text(data.decode("utf-8-sig", errors="replace")))
    if file_kind == "docx":
        return _cut(docx_text(data))
    return ""


def _cut(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + CUT_NOTE


# WebVTT ------------------------------------------------------------------------------------


def _stamp(match: re.Match) -> str:
    hours, minutes, seconds = match.group(1), int(match.group(2)), int(match.group(3))
    if hours and int(hours):
        return f"{int(hours)}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _cue_text(lines: list[str]) -> tuple[str, str]:
    """(speaker, text) of one cue's payload lines."""
    speaker = ""
    parts = []
    for line in lines:
        voice = _VOICE.search(line)
        if voice and not speaker:
            speaker = " ".join(html.unescape(voice.group(1)).split())
        text = " ".join(html.unescape(_TAG.sub("", line)).split())
        if text:
            parts.append(text)
    return speaker, " ".join(parts)


def vtt_text(raw: str) -> str:
    """Speaker lines from a WebVTT file. Raises ``TranscriptError`` if it is no WebVTT."""
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or not lines[0].lstrip("\ufeff").startswith("WEBVTT"):
        raise TranscriptError("Not a WebVTT file.")
    blocks: list[list[str]] = []
    block: list[str] = []
    for line in lines[1:]:
        if line.strip():
            block.append(line)
        elif block:
            blocks.append(block)
            block = []
    if block:
        blocks.append(block)

    out: list[list[str]] = []  # [stamp, speaker, text]
    for block in blocks:
        timing_at = next((i for i, line in enumerate(block) if _TIMING.match(line.strip())), None)
        if timing_at is None:
            continue  # NOTE, STYLE, REGION or the header's own lines
        speaker, text = _cue_text(block[timing_at + 1 :])
        if not text:
            continue
        stamp = _stamp(_TIMING.match(block[timing_at].strip()))
        if out and (speaker == out[-1][1] or (not speaker and out[-1][1])):
            out[-1][2] += " " + text
            continue
        out.append([stamp, speaker, text])
    return "\n".join(
        f"[{stamp}] {speaker}: {text}" if speaker else f"[{stamp}] {text}"
        for stamp, speaker, text in out
    )


# Word --------------------------------------------------------------------------------------


def _check_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            unpacked = sum(info.file_size for info in archive.infolist())
            if "word/document.xml" not in archive.namelist():
                raise TranscriptError("No Word document in the archive.")
    except zipfile.BadZipFile as exc:
        raise TranscriptError("Not a Word file.") from exc
    if unpacked > MAX_UNPACKED:
        raise TranscriptError("The Word file unpacks too large.")


def docx_text(data: bytes) -> str:
    """Paragraphs and tables of a ``.docx`` in document order."""
    _check_archive(data)
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises many kinds on broken files
        raise TranscriptError("The Word file cannot be read.") from exc
    out: list[str] = []
    size = 0
    for element in document.element.body.iterchildren():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "p":
            line = _paragraph(Paragraph(element, document))
        elif tag == "tbl":
            line = _table(Table(element, document))
        else:
            continue
        out.append(line)
        size += len(line) + 1
        if size > MAX_CHARS:
            break
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _paragraph(paragraph) -> str:
    text = " ".join(paragraph.text.split())
    if not text:
        return ""
    style = (paragraph.style.name if paragraph.style is not None else "") or ""
    if style.lower().startswith(("heading", "überschrift")):
        level = "".join(ch for ch in style if ch.isdigit())[:1] or "1"
        return f"{'#' * min(int(level), 6)} {text}"
    if style.lower().startswith(("list", "liste")):
        return f"- {text}"
    return text


def _table(table) -> str:
    rows = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            value = " ".join(cell.text.split())
            if not cells or value != cells[-1]:  # merged cells repeat their text
                cells.append(value)
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)
