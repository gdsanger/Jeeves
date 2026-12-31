"""The date a document carries, read from its text by code (ADR 0147).

An upload's own date is not the day it was uploaded. ``find`` looks for it in a fixed order,
never with a model:

1. a date behind a label that names the document's date ("Rechnungsdatum: 31.08.2026"),
2. a place and a date alone on a line, as letters carry it ("Landshut, den 12. Dezember 2026"),
3. a date behind the plain label "Datum",
4. a date alone on a line near the top.

Other dates (due date, date of delivery or birth) are never taken: no date is better than a
wrong one, the upload day stands in and the person can set the date on the source page.
``plausible`` refuses a date after the upload day; that is a misread or a due date.
"""

from __future__ import annotations

import re
from datetime import date

HEAD_CHARS = 2_000
SCAN_CHARS = 20_000
EARLIEST_YEAR = 1950

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("januar", "jan", "jänner", "january"),
            ("februar", "feb", "february"),
            ("märz", "mär", "mrz", "maerz", "march", "mar"),
            ("april", "apr"),
            ("mai", "may"),
            ("juni", "jun", "june"),
            ("juli", "jul", "july"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("oktober", "okt", "october", "oct"),
            ("november", "nov"),
            ("dezember", "dez", "december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE = (
    r"(?:(?P<iso>\d{4}-\d{2}-\d{2})"
    r"|(?P<d>\d{1,2})\.[ ]?(?P<m>\d{1,2})\.[ ]?(?P<y>\d{4}|\d{2})"
    rf"|(?P<d2>\d{{1,2}})\.?[ ](?P<name>{_MONTH})\.?[ ](?P<y2>\d{{4}}))(?!\d)"
)
_DAY = r"(?:(?:mo|di|mi|do|fr|sa|so)[a-z]*\.?,?[ ]+)?"
_LABELS = (
    r"rechnungsdatum|belegdatum|ausstellungsdatum|briefdatum|bescheiddatum|dokumentdatum"
    r"|vertragsdatum|auszugsdatum|datum[ ]der[ ](?:rechnung|ausstellung)"
    r"|(?:rechnung|beleg|bescheid|kontoauszug)[ ]vom|ausgestellt[ ]am"
    r"|invoice[ ]date|date[ ]of[ ]issue|issue[ ]date"
)
_FLAGS = re.IGNORECASE | re.MULTILINE
_GAP = r"[ \t]*[:.]?\s{0,3}"
_BY_LABEL = re.compile(rf"(?<!\w)(?:{_LABELS}){_GAP}{_DAY}{_DATE}", _FLAGS)
_BY_PLACE = re.compile(
    rf"^[ \t]*[^\W\d_][\w .()/-]{{1,40}},[ ]*(?:den[ ]+|am[ ]+)?{_DATE}[ \t]*$", _FLAGS
)
_BY_DATUM = re.compile(rf"(?<![\w-])(?:datum|date){_GAP}{_DAY}{_DATE}", _FLAGS)
_ALONE = re.compile(rf"^[ \t]*(?:den[ ]+)?{_DAY}{_DATE}[ \t]*$", _FLAGS)
_MAIL_HEADER = re.compile(rf"^Datum:[ ]{_DATE}", _FLAGS)


def _value(match: re.Match) -> date | None:
    try:
        if match["iso"]:
            return date.fromisoformat(match["iso"])
        if match["name"]:
            return date(int(match["y2"]), _MONTHS[match["name"].lower()], int(match["d2"]))
        year = int(match["y"])
        return date(year + 2000 if year < 100 else year, int(match["m"]), int(match["d"]))
    except ValueError:
        return None


def plausible(value: date | None, *, uploaded_on: date) -> bool:
    return value is not None and value.year >= EARLIEST_YEAR and value <= uploaded_on


def find(text: str, *, uploaded_on: date, mail_file: bool = False) -> date | None:
    """The document's date, or ``None`` if its text names none for certain. An uploaded mail
    file (.eml, .msg) is dated by its own header, never by a date in its body or attachments."""
    text = (text or "")[:SCAN_CHARS]
    head = text[:HEAD_CHARS]
    if mail_file:
        steps = [(_MAIL_HEADER, head)]
    else:
        steps = [(_BY_LABEL, text), (_BY_PLACE, head), (_BY_DATUM, text), (_ALONE, head)]
    for pattern, where in steps:
        for match in pattern.finditer(where):
            value = _value(match)
            if plausible(value, uploaded_on=uploaded_on):
                return value
    return None


def parse_iso(value) -> date | None:
    """A date a skill returned as ``YYYY-MM-DD``; anything else is no date."""
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
