"""Plain text from uploaded files: PDF text layer, spreadsheets (ADR 0066) and text formats.
Images and scans are read by vision (ADR 0047), not here."""

from __future__ import annotations

import io

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from . import spreadsheets

TEXT_TYPES = {
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/csv",
}


class ExtractionError(Exception):
    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


def extract(data: bytes, content_type: str, filename: str = "") -> str:
    """Return the text of a file, or ``""`` if the format carries none we can read. The file
    name counts case-insensitively (``.XLSX``)."""
    content_type = (content_type or "").split(";")[0].strip().lower()
    name = filename.lower()
    if content_type == "application/pdf" or name.endswith(".pdf"):
        return _pdf(data)
    sheet_kind = spreadsheets.kind(content_type, name)
    if sheet_kind:
        try:
            return spreadsheets.extract(data, sheet_kind)
        except spreadsheets.SpreadsheetError as exc:
            raise ExtractionError(str(exc), reason="spreadsheet_unreadable") from exc
    if (
        content_type.startswith("text/")
        or content_type in TEXT_TYPES
        or name.endswith((".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".xml"))
    ):
        return data.decode("utf-8", errors="replace").strip()
    return ""


def _pdf(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise ExtractionError("PDF could not be read.", reason="pdf_unreadable") from exc
    parts = []
    for number, text in enumerate(pages, start=1):
        if text:
            parts.append(text if number == 1 else f"## Seite {number}\n\n{text}")
    return "\n\n".join(parts).strip()
