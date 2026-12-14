"""Text from spreadsheets (xlsx/xlsm, xls, ods, csv/tsv) for the context index (ADR 0066).

Every sheet becomes a Markdown-like table under ``## Blatt: <name>``: one line per row, cells
separated by ``|``, empty rows and trailing empty columns dropped. Formulas count with the
value Excel (or LibreOffice) last calculated and saved, never with the formula itself; a file
that was never calculated (some generated exports) has no value there, and the cell stays
empty. Nothing here evaluates a formula.

Large sheets are cut: at most ``MAX_ROWS`` rows and ``MAX_COLUMNS`` columns per sheet,
``MAX_SHEETS`` sheets and ``MAX_CHARS`` characters in all. A cut is stated in the text, so a
search hit never pretends to be the whole file.

Reading never trusts the file: openpyxl reads with defusedxml present (entity expansion
refused), ODS is parsed with defusedxml directly, and only the cells are read, no macros,
links or embedded objects.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import zipfile
from collections.abc import Iterable, Iterator

MAX_SHEETS = 30
MAX_ROWS = 2000
MAX_COLUMNS = 40
MAX_CELL_CHARS = 300
MAX_CHARS = 400_000

XLSX_TYPES = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
}
XLS_TYPES = {"application/vnd.ms-excel"}
ODS_TYPES = {"application/vnd.oasis.opendocument.spreadsheet"}
CSV_TYPES = {"text/csv", "application/csv", "text/tab-separated-values"}

XLSX_SUFFIXES = (".xlsx", ".xlsm")
XLS_SUFFIXES = (".xls",)
ODS_SUFFIXES = (".ods",)
CSV_SUFFIXES = (".csv", ".tsv")


class SpreadsheetError(Exception):
    """The file claims to be a spreadsheet but cannot be read (broken, encrypted, wrong type)."""


def kind(content_type: str, filename: str) -> str:
    """``xlsx``, ``xls``, ``ods``, ``csv`` or ``""``. The name decides before the type, because
    mail clients often send spreadsheets as ``application/octet-stream``."""
    name = (filename or "").lower()
    content_type = (content_type or "").split(";")[0].strip().lower()
    if name.endswith(XLSX_SUFFIXES):
        return "xlsx"
    if name.endswith(XLS_SUFFIXES):
        return "xls"
    if name.endswith(ODS_SUFFIXES):
        return "ods"
    if name.endswith(CSV_SUFFIXES):
        return "csv"
    if content_type in XLSX_TYPES:
        return "xlsx"
    if content_type in XLS_TYPES:
        return "xls"
    if content_type in ODS_TYPES:
        return "ods"
    if content_type in CSV_TYPES:
        return "csv"
    return ""


def extract(data: bytes, file_kind: str) -> str:
    readers = {"xlsx": _xlsx, "xls": _xls, "ods": _ods, "csv": _csv}
    try:
        sheets = readers[file_kind](data)
        return _render(sheets)
    except SpreadsheetError:
        raise
    except Exception as exc:  # noqa: BLE001 - three libraries, each with its own error zoo
        raise SpreadsheetError(f"{file_kind} could not be read: {type(exc).__name__}") from exc


# --- readers: each yields (sheet name, rows as iterables of raw values) ----------------------


def _xlsx(data: bytes) -> Iterator[tuple[str, Iterable[Iterable[object]]]]:
    import openpyxl

    # read_only streams rows; data_only gives the cached value instead of the formula.
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in book.worksheets:
            yield sheet.title, sheet.iter_rows(values_only=True)
    finally:
        book.close()


def _xls(data: bytes) -> Iterator[tuple[str, Iterable[Iterable[object]]]]:
    import xlrd

    book = xlrd.open_workbook(file_contents=data, on_demand=True)
    for index in range(book.nsheets):
        sheet = book.sheet_by_index(index)
        yield sheet.name, (_xls_row(book, sheet, r) for r in range(sheet.nrows))
        book.unload_sheet(index)


def _xls_row(book, sheet, row: int) -> list[object]:
    import xlrd

    values = []
    for cell in sheet.row(row)[: MAX_COLUMNS + 1]:
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                values.append(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
            except (ValueError, OverflowError):
                values.append(cell.value)
        elif cell.ctype in (xlrd.XL_CELL_ERROR, xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
            values.append(None)
        elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
            values.append(bool(cell.value))
        else:
            values.append(cell.value)
    return values


_ODS_NS = {  # namespace URIs; tags are "{uri}name" in ElementTree
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
}


def _ns(prefix: str) -> str:
    return "{" + _ODS_NS[prefix] + "}"


def _ods(data: bytes) -> Iterator[tuple[str, Iterable[Iterable[object]]]]:
    from defusedxml import ElementTree

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = ElementTree.fromstring(archive.read("content.xml"))
    t = _ns("table")
    for table in root.iter(f"{t}table"):
        yield table.get(f"{t}name", ""), _ods_rows(table)


def _ods_rows(table) -> Iterator[list[object]]:
    t = _ns("table")
    o = _ns("office")
    text_p = _ns("text") + "p"
    emitted = 0
    for row in table.iter(f"{t}table-row"):
        cells: list[object] = []
        for cell in row:
            if cell.tag not in (f"{t}table-cell", f"{t}covered-table-cell"):
                continue
            repeat = min(int(cell.get(f"{t}number-columns-repeated", "1")), MAX_COLUMNS + 1)
            value_type = cell.get(f"{o}value-type")
            if value_type in ("float", "percentage", "currency"):
                value: object = float(cell.get(f"{o}value", "0"))
            elif value_type == "date":
                value = _iso(cell.get(f"{o}date-value", ""))
            elif value_type == "boolean":
                value = cell.get(f"{o}boolean-value") == "true"
            else:
                value = "\n".join("".join(p.itertext()) for p in cell.iter(text_p)) or None
            cells.extend([value] * repeat)
            if len(cells) > MAX_COLUMNS:
                break
        # LibreOffice pads sheets with one huge repeated empty row; never multiply that out.
        repeat_rows = int(row.get(f"{t}number-rows-repeated", "1"))
        if not any(_text(v) for v in cells):
            repeat_rows = 1
        for _ in range(min(repeat_rows, MAX_ROWS + 1 - emitted)):
            emitted += 1
            yield cells
        if emitted > MAX_ROWS:
            return


def _iso(value: str) -> object:
    try:
        return dt.datetime.fromisoformat(value)
    except ValueError:
        return value


def _csv(data: bytes) -> Iterator[tuple[str, Iterable[Iterable[object]]]]:
    text = _decode(data)
    sample = text[:20_000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
    except csv.Error:
        dialect = csv.excel
    yield "", csv.reader(io.StringIO(text), dialect)


def _decode(data: bytes) -> str:
    """CSV from Excel is often Windows-1252, from everything else UTF-8 (with or without BOM)."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


# --- rendering ------------------------------------------------------------------------------


def _render(sheets: Iterable[tuple[str, Iterable[Iterable[object]]]]) -> str:
    parts: list[str] = []
    total = 0
    sheet_count = 0
    for name, rows in sheets:
        sheet_count += 1
        if sheet_count > MAX_SHEETS:
            parts.append(f"(Weitere Blätter ab Nr. {sheet_count} nicht übernommen.)")
            break
        body = _sheet(rows, budget=MAX_CHARS - total)
        if not body:
            continue
        heading = f"## Blatt: {name}" if name else ""
        block = f"{heading}\n\n{body}" if heading else body
        parts.append(block)
        total += len(block)
        if total >= MAX_CHARS:
            parts.append("(Text gekürzt: Die Datei ist größer als der Index aufnimmt.)")
            break
    return "\n\n".join(parts).strip()


def _sheet(rows: Iterable[Iterable[object]], *, budget: int) -> str:
    lines: list[str] = []
    width = 0
    used = 0
    cut_rows = cut_columns = False
    seen = 0
    for raw in rows:
        values = [_text(v) for v in list(raw)[: MAX_COLUMNS + 1]]
        if len(values) > MAX_COLUMNS:
            cut_columns = cut_columns or any(values[MAX_COLUMNS:])
            values = values[:MAX_COLUMNS]
        while values and not values[-1]:
            values.pop()
        if not values:
            continue
        seen += 1
        if seen > MAX_ROWS:
            cut_rows = True
            break
        line = "| " + " | ".join(values) + " |"
        if used + len(line) > budget:
            cut_rows = True
            break
        lines.append(line)
        used += len(line) + 1
        if len(lines) == 1:
            width = len(values)
            separator = "|" + "---|" * width
            lines.append(separator)
            used += len(separator) + 1
    if not lines:
        return ""
    if len(lines) == 2:
        lines.pop()  # a single row is no table: drop the header separator
    if cut_rows:
        lines.append(f"(Blatt gekürzt: nur die ersten {seen - 1} Zeilen mit Inhalt übernommen.)")
    if cut_columns:
        lines.append(f"(Blatt gekürzt: nur die ersten {MAX_COLUMNS} Spalten übernommen.)")
    return "\n".join(lines)


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "WAHR" if value else "FALSCH"
    elif isinstance(value, float):
        text = str(int(value)) if value.is_integer() and abs(value) < 1e15 else repr(value)
    elif isinstance(value, dt.datetime):
        text = (
            value.strftime("%d.%m.%Y")
            if value.time() == dt.time()
            else value.strftime("%d.%m.%Y %H:%M")
        )
    elif isinstance(value, dt.date):
        text = value.strftime("%d.%m.%Y")
    elif isinstance(value, dt.time):
        text = value.strftime("%H:%M:%S")
    else:
        text = str(value)
    text = " ".join(text.split()).replace("|", "/")
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS] + "…"
    return text
