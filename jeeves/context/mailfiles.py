"""Text of mail files a person uploads: ``.eml`` (RFC 822) and Outlook ``.msg`` (ADR 0071).

A mail saved from a mail client is read by code, without a model, into one text:

- a header block (``Betreff``, ``Von``, ``An``, ``Cc``, ``Datum`` in Europe/Berlin),
- the body: the plain-text part if the mail has one, otherwise its HTML part as text,
- one section ``## Anhang: <name>`` per attachment, read by the same extractors as any upload
  (PDF text layer, spreadsheets, text formats, a mail inside the mail). An attachment without
  readable text (an image, a Word file) is named with a note, never guessed at.

Attachments are not stored as uploads of their own: the file is one source, and reading it
again (``reextract_uploads``) writes nothing but its text. Inline images of an HTML body
(signature logos) are skipped. Limits: ``MAX_ATTACHMENTS`` attachments, mails nested at most
``MAX_DEPTH`` deep, ``MAX_CHARS`` characters in all; every cut is stated in the text.

The file is untrusted input. The ``.eml`` parser is the standard library's; the ``.msg``
reader (``olefile``) reads only the MAPI properties named below, never runs or follows
anything, and an RTF-only body (rare, very old Outlook) is not read.
"""

from __future__ import annotations

import datetime as dt
import email
import io
import struct
from collections.abc import Callable
from email import policy
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from jeeves.connections.m365 import html_to_text

MAX_ATTACHMENTS = 20
MAX_DEPTH = 2
MAX_CHARS = 400_000

EML_TYPES = {"message/rfc822"}
MSG_TYPES = {"application/vnd.ms-outlook", "application/x-msg", "application/x-outlook-msg"}
EML_SUFFIXES = (".eml",)
MSG_SUFFIXES = (".msg",)

BERLIN = ZoneInfo("Europe/Berlin")

# Reads an attachment: (data, content_type, filename, depth) -> text; raises on broken files.
ReadAttachment = Callable[[bytes, str, str, int], str]


class MailFileError(Exception):
    """The file claims to be a mail but cannot be read as one."""


def kind(content_type: str, filename: str) -> str:
    """``eml``, ``msg`` or ``""``. The name decides before the type, because browsers and mail
    clients often send these files as ``application/octet-stream``."""
    name = (filename or "").lower()
    content_type = (content_type or "").split(";")[0].strip().lower()
    if name.endswith(EML_SUFFIXES):
        return "eml"
    if name.endswith(MSG_SUFFIXES):
        return "msg"
    if content_type in EML_TYPES:
        return "eml"
    if content_type in MSG_TYPES:
        return "msg"
    return ""


def extract(data: bytes, file_kind: str, read_attachment: ReadAttachment, depth: int = 0) -> str:
    mail = _eml(data) if file_kind == "eml" else _msg(data)
    return _cut(_render(mail, read_attachment, depth))


class _Mail:
    def __init__(self):
        self.subject = self.sender = self.to = self.cc = ""
        self.date: dt.datetime | None = None
        self.body = ""
        # (name, content_type, data) or (name, "", _Mail) for a mail inside the mail.
        self.attachments: list[tuple[str, str, bytes | _Mail]] = []

    def is_empty(self) -> bool:
        return not any((self.subject, self.sender, self.to, self.date, self.body)) and not (
            self.attachments
        )


def _render(mail: _Mail, read_attachment: ReadAttachment, depth: int) -> str:
    lines = []
    for label, value in (
        ("Betreff", mail.subject),
        ("Von", mail.sender),
        ("An", mail.to),
        ("Cc", mail.cc),
        ("Datum", _date(mail.date)),
    ):
        if value:
            lines.append(f"{label}: {' '.join(value.split())}")
    parts = ["\n".join(lines)] if lines else []
    if mail.body.strip():
        parts.append(mail.body.strip())
    shown = mail.attachments[:MAX_ATTACHMENTS]
    for name, content_type, payload in shown:
        text = _attachment(content_type, name, payload, read_attachment, depth)
        parts.append(f"## Anhang: {name}\n\n{text}")
    if len(mail.attachments) > MAX_ATTACHMENTS:
        rest = len(mail.attachments) - MAX_ATTACHMENTS
        parts.append(f"(Weitere {rest} Anhänge nicht übernommen.)")
    return "\n\n".join(part for part in parts if part).strip()


def _attachment(content_type, name, payload, read_attachment, depth) -> str:
    if isinstance(payload, _Mail):
        if depth + 1 > MAX_DEPTH:
            return "(Weitergeleitete Mail, zu tief verschachtelt, nicht gelesen.)"
        return _render(payload, read_attachment, depth + 1) or "(Leere Mail.)"
    try:
        text = read_attachment(payload, content_type, name, depth + 1)
    except Exception as exc:  # noqa: BLE001 - one broken attachment never hides the mail
        reason = getattr(exc, "reason", "") or type(exc).__name__
        return f"(Anhang nicht lesbar: {reason})"
    return text.strip() or "(Kein lesbarer Text, z. B. ein Bild oder ein Office-Dokument.)"


def _cut(text: str) -> str:
    if len(text) <= MAX_CHARS:
        return text
    return (
        text[:MAX_CHARS].rstrip()
        + "\n\n(Text gekürzt: Die Mail ist größer als der Index aufnimmt.)"
    )


def _date(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.astimezone(BERLIN).strftime("%d.%m.%Y %H:%M")


# --- .eml -------------------------------------------------------------------------------------


def _eml(data: bytes) -> _Mail:
    try:
        message = email.message_from_bytes(data, policy=policy.default)
    except Exception as exc:  # noqa: BLE001 - the parser is lenient; anything else is broken
        raise MailFileError("Mail could not be parsed.") from exc
    mail = _eml_mail(message)
    if mail.is_empty():
        raise MailFileError("The file holds no mail.")
    return mail


def _header(message: EmailMessage, name: str) -> str:
    try:
        return str(message.get(name, "") or "")
    except Exception:  # noqa: BLE001 - a malformed header is skipped, the mail still reads
        return ""


def _eml_mail(message: EmailMessage) -> _Mail:
    mail = _Mail()
    mail.subject = _header(message, "Subject")
    mail.sender = _header(message, "From")
    mail.to = _header(message, "To")
    mail.cc = _header(message, "Cc")
    raw_date = _header(message, "Date")
    if raw_date:
        try:
            mail.date = parsedate_to_datetime(raw_date)
        except (TypeError, ValueError):
            mail.date = None
    body = message.get_body(preferencelist=("plain", "html"))
    if body is not None:
        text = _part_text(body)
        mail.body = html_to_text(text) if body.get_content_subtype() == "html" else text
    for part in message.iter_attachments():
        _eml_attachment(mail, part)
    return mail


def _eml_attachment(mail: _Mail, part: EmailMessage) -> None:
    content_type = part.get_content_type()
    name = part.get_filename() or ""
    if content_type == "message/rfc822":
        inner = part.get_payload()
        inner = inner[0] if isinstance(inner, list) and inner else inner
        if isinstance(inner, EmailMessage):
            nested = _eml_mail(inner)
            mail.attachments.append((name or nested.subject or "Mail", "", nested))
            return
    inline = not name or part.get_content_disposition() == "inline"
    if part.get_content_maintype() == "image" and part.get("Content-ID") and inline:
        return  # an image of the HTML body, e.g. a logo in the signature
    data = part.get_payload(decode=True) or b""
    mail.attachments.append((name or "Anhang", content_type, data))


def _part_text(part: EmailMessage) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except (LookupError, ValueError, AssertionError):
        pass
    data = part.get_payload(decode=True) or b""
    return data.decode(part.get_content_charset() or "utf-8", errors="replace")


# --- .msg (Outlook, OLE compound file) --------------------------------------------------------

# MAPI property ids read here, nothing else.
_SUBJECT = 0x0037
_SENDER_NAME = 0x0C1A
_SENDER_ADDRESS = 0x0C1F
_SENDER_SMTP = 0x5D01
_DISPLAY_TO = 0x0E04
_DISPLAY_CC = 0x0E03
_BODY = 0x1000
_HTML = 0x1013
_SUBMIT_TIME = 0x0039
_DELIVERY_TIME = 0x0E06
_CODEPAGE = 0x3FFD
_INTERNET_CODEPAGE = 0x3FDE
_RECIPIENT_TYPE = 0x0C15
_RECIPIENT_NAME = 0x3001
_RECIPIENT_ADDRESS = 0x3003
_RECIPIENT_SMTP = 0x39FE
_ATTACH_LONG_NAME = 0x3707
_ATTACH_NAME = 0x3704
_ATTACH_DISPLAY_NAME = 0x3001
_ATTACH_MIME = 0x370E
_ATTACH_DATA = 0x3701

_FILETIME_EPOCH = dt.datetime(1601, 1, 1, tzinfo=dt.UTC)


def _msg(data: bytes) -> _Mail:
    import olefile

    # Magic checked here: olefile takes short bytes for a file name.
    if not data.startswith(olefile.MAGIC):
        raise MailFileError("Not an Outlook message file.")
    try:
        with olefile.OleFileIO(io.BytesIO(data)) as ole:
            mail = _MsgReader(ole, [], header_size=32).mail(depth=0)
    except MailFileError:
        raise
    except Exception as exc:  # noqa: BLE001 - olefile raises many kinds on a broken file
        raise MailFileError("Outlook message could not be read.") from exc
    if mail.is_empty():
        raise MailFileError("The file holds no mail.")
    return mail


class _MsgReader:
    """Properties of one message (or recipient/attachment) storage inside a .msg file.
    ``header_size`` is the length of the properties stream's header: 32 for the top-level
    message, 24 for an embedded message, 8 for recipients and attachments."""

    def __init__(self, ole, prefix: list[str], *, header_size: int):
        self.ole = ole
        self.prefix = prefix
        self.fixed = self._fixed_properties(header_size)
        codepage = self.fixed.get(_CODEPAGE) or self.fixed.get(_INTERNET_CODEPAGE)
        self.codec = _codec(codepage)

    def _path(self, name: str) -> list[str]:
        return [*self.prefix, name]

    def _stream(self, name: str) -> bytes | None:
        path = self._path(name)
        if not self.ole.exists(path) or self.ole.get_type(path) != 2:  # 2 = stream
            return None
        return self.ole.openstream(path).read()

    def string(self, prop: int) -> str:
        raw = self._stream(f"__substg1.0_{prop:04X}001F")
        if raw is not None:
            return raw.decode("utf-16-le", errors="replace").rstrip("\x00")
        raw = self._stream(f"__substg1.0_{prop:04X}001E")
        if raw is not None:
            return raw.decode(self.codec, errors="replace").rstrip("\x00")
        return ""

    def binary(self, prop: int) -> bytes | None:
        return self._stream(f"__substg1.0_{prop:04X}0102")

    def _fixed_properties(self, header_size: int) -> dict[int, object]:
        raw = self._stream("__properties_version1.0")
        values: dict[int, object] = {}
        if not raw:
            return values
        for offset in range(header_size, len(raw) - 15, 16):
            prop_type, prop_id = struct.unpack_from("<HH", raw, offset)
            value = raw[offset + 8 : offset + 16]
            if prop_type == 0x0003:  # PT_LONG
                values[prop_id] = struct.unpack_from("<i", value)[0]
            elif prop_type == 0x0040:  # PT_SYSTIME (FILETIME, 100 ns since 1601)
                ticks = struct.unpack_from("<Q", value)[0]
                if ticks:
                    try:
                        values[prop_id] = _FILETIME_EPOCH + dt.timedelta(microseconds=ticks // 10)
                    except OverflowError:
                        pass
        return values

    def children(self, marker: str) -> list[str]:
        names = set()
        for entry in self.ole.listdir(streams=False, storages=True):
            if entry[: len(self.prefix)] == self.prefix and len(entry) == len(self.prefix) + 1:
                if entry[-1].startswith(marker):
                    names.add(entry[-1])
        return sorted(names)

    def mail(self, depth: int) -> _Mail:
        mail = _Mail()
        mail.subject = self.string(_SUBJECT)
        name = self.string(_SENDER_NAME)
        address = self.string(_SENDER_SMTP) or self.string(_SENDER_ADDRESS)
        if address and "@" not in address:
            address = ""  # an Exchange DN (/O=…) says nothing to a reader
        mail.sender = (
            f"{name} <{address}>" if name and address and name != address else (address or name)
        )
        to, cc = self._recipients()
        mail.to = ", ".join(to) or self.string(_DISPLAY_TO)
        mail.cc = ", ".join(cc) or self.string(_DISPLAY_CC)
        date = self.fixed.get(_SUBMIT_TIME) or self.fixed.get(_DELIVERY_TIME)
        mail.date = date if isinstance(date, dt.datetime) else None
        mail.body = self.string(_BODY)
        if not mail.body.strip():
            html = self.binary(_HTML)
            if html:
                mail.body = html_to_text(_decode_html(html, self.codec))
            else:
                mail.body = html_to_text(self.string(_HTML))
        for storage in self.children("__attach_version1.0_"):
            self._attachment(mail, storage, depth)
        return mail

    def _recipients(self) -> tuple[list[str], list[str]]:
        to, cc = [], []
        for storage in self.children("__recip_version1.0_"):
            recipient = _MsgReader(self.ole, self._path(storage), header_size=8)
            name = recipient.string(_RECIPIENT_NAME)
            address = recipient.string(_RECIPIENT_SMTP) or recipient.string(_RECIPIENT_ADDRESS)
            if address and "@" not in address:
                address = ""
            label = (
                f"{name} <{address}>" if name and address and name != address else (address or name)
            )
            if not label:
                continue
            kind_ = recipient.fixed.get(_RECIPIENT_TYPE, 1)
            if kind_ == 1:
                to.append(label)
            elif kind_ == 2:
                cc.append(label)
            # 3 = Bcc: not shown, like a received mail would not show it
        return to, cc

    def _attachment(self, mail: _Mail, storage: str, depth: int) -> None:
        item = _MsgReader(self.ole, self._path(storage), header_size=8)
        name = (
            item.string(_ATTACH_LONG_NAME)
            or item.string(_ATTACH_NAME)
            or item.string(_ATTACH_DISPLAY_NAME)
        )
        embedded = item._path(f"__substg1.0_{_ATTACH_DATA:04X}000D")
        if self.ole.exists(embedded) and self.ole.get_type(embedded) == 1:  # 1 = storage
            if depth + 1 > MAX_DEPTH:
                mail.attachments.append((name or "Mail", "", _Mail()))
                return
            nested = _MsgReader(self.ole, embedded, header_size=24).mail(depth + 1)
            mail.attachments.append((name or nested.subject or "Mail", "", nested))
            return
        data = item.binary(_ATTACH_DATA)
        if data is None:
            return  # a link or an OLE object without data: nothing to read
        mail.attachments.append((name or "Anhang", item.string(_ATTACH_MIME), data))


def _codec(codepage) -> str:
    if not isinstance(codepage, int) or codepage <= 0:
        return "cp1252"
    if codepage == 65001:
        return "utf-8"
    name = f"cp{codepage}"
    try:
        "".encode(name)
    except LookupError:
        return "cp1252"
    return name


def _decode_html(data: bytes, codec: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(codec, errors="replace")
