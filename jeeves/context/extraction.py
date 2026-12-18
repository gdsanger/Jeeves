"""Plain text from uploaded files: PDF text layer, spreadsheets (ADR 0066), mail files (.eml,
.msg, ADR 0071), meeting transcripts (.vtt) and Word files (.docx, ADR 0103) and text formats.
Images and scans are read by vision (ADR 0047), not here."""

from __future__ import annotations

import io

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from . import mailfiles, spreadsheets, transcripts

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


def readable_by_code(content_type: str, filename: str) -> bool:
    """Whether code reads this format although Jeeves stored it without text before: the
    formats ``reextract_uploads`` reads again (spreadsheets ADR 0066, mail files ADR 0071,
    transcripts and Word files ADR 0103)."""
    return bool(
        spreadsheets.kind(content_type, filename)
        or mailfiles.kind(content_type, filename)
        or transcripts.kind(content_type, filename)
    )


def extract(data: bytes, content_type: str, filename: str = "", depth: int = 0) -> str:
    """Return the text of a file, or ``""`` if the format carries none we can read. The file
    name counts case-insensitively (``.XLSX``). ``depth`` counts mails inside mails."""
    content_type = (content_type or "").split(";")[0].strip().lower()
    name = (filename or "").lower()
    if content_type == "application/pdf" or name.endswith(".pdf"):
        return _pdf(data)
    mail_kind = mailfiles.kind(content_type, name)
    if mail_kind:
        if depth > mailfiles.MAX_DEPTH:
            return ""
        try:
            return mailfiles.extract(data, mail_kind, extract, depth)
        except mailfiles.MailFileError as exc:
            raise ExtractionError(str(exc), reason="mail_unreadable") from exc
    sheet_kind = spreadsheets.kind(content_type, name)
    if sheet_kind:
        try:
            return spreadsheets.extract(data, sheet_kind)
        except spreadsheets.SpreadsheetError as exc:
            raise ExtractionError(str(exc), reason="spreadsheet_unreadable") from exc
    transcript_kind = transcripts.kind(content_type, name)
    if transcript_kind:
        try:
            return transcripts.extract(data, transcript_kind)
        except transcripts.TranscriptError as exc:
            raise ExtractionError(str(exc), reason=f"{transcript_kind}_unreadable") from exc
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
