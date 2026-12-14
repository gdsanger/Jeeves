"""Mail files (.eml, .msg) in the context index (ADR 0071)."""

import datetime as dt
import io
import struct
import tempfile
from email.message import EmailMessage

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from jeeves.context import mailfiles, service
from jeeves.context.extraction import ExtractionError, extract, readable_by_code
from jeeves.context.models import Source
from jeeves.context.test_spreadsheets import XLSX, xlsx
from jeeves.storage.models import Upload

# --- a minimal OLE compound file writer, enough for olefile to read a .msg -------------------

_FREE, _END, _FATSECT, _NOSTREAM = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFF
_SECTOR, _MINI, _CUTOFF = 512, 64, 4096


def compound_file(tree: dict) -> bytes:
    """An OLE compound file (version 3) holding ``tree``: a name maps to bytes (a stream) or a
    dict (a storage). Small streams go to the mini stream, like Outlook writes them."""
    entries = [{"name": "Root Entry", "type": 5, "kids": []}]

    def add(node: dict, parent: int):
        for name, value in node.items():
            index = len(entries)
            entries[parent]["kids"].append(index)
            if isinstance(value, dict):
                entries.append({"name": name, "type": 1, "kids": []})
                add(value, index)
            else:
                entries.append({"name": name, "type": 2, "data": value, "kids": []})

    add(tree, 0)

    mini = bytearray()
    minifat: list[int] = []
    big = [e for e in entries if e["type"] == 2 and len(e["data"]) >= _CUTOFF]
    for entry in entries:
        if entry["type"] == 2 and len(entry["data"]) < _CUTOFF:
            count = max(1, -(-len(entry["data"]) // _MINI)) if entry["data"] else 0
            entry["start"] = len(minifat) if count else _END
            minifat += [len(minifat) + i + 1 for i in range(count)]
            if count:
                minifat[-1] = _END
            mini += entry["data"].ljust(count * _MINI, b"\x00")

    sectors: list[bytes] = []
    fat: list[int] = []

    def place(data: bytes) -> int:
        count = -(-len(data) // _SECTOR)
        if not count:
            return _END
        start = len(sectors)
        for i in range(count):
            sectors.append(data[i * _SECTOR : (i + 1) * _SECTOR].ljust(_SECTOR, b"\x00"))
            fat.append(start + i + 1)
        fat[-1] = _END
        return start

    root_start = place(bytes(mini))
    for entry in big:
        entry["start"] = place(entry["data"])
    minifat_bytes = struct.pack(f"<{len(minifat)}I", *minifat) if minifat else b""
    minifat_start = place(minifat_bytes.ljust(-(-len(minifat_bytes) // _SECTOR) * _SECTOR, b"\xff"))
    minifat_count = -(-len(minifat_bytes) // _SECTOR)

    directory = bytearray()
    for index, entry in enumerate(entries):
        name = entry["name"].encode("utf-16-le") + b"\x00\x00"
        kids = entry["kids"]
        child = kids[0] if kids else _NOSTREAM
        right = _NOSTREAM
        for parent in entries:
            siblings = parent["kids"]
            if index in siblings and siblings.index(index) + 1 < len(siblings):
                right = siblings[siblings.index(index) + 1]
        if entry["type"] == 5:
            start, size = (root_start, len(mini)) if mini else (_END, 0)
        elif entry["type"] == 2:
            start, size = entry["start"], len(entry["data"])
        else:
            start, size = 0, 0
        directory += name.ljust(64, b"\x00")
        directory += struct.pack("<HBBIII", len(name), entry["type"], 1, _NOSTREAM, right, child)
        directory += b"\x00" * 16 + struct.pack("<IQQIII", 0, 0, 0, start, size, 0)
    while len(directory) % _SECTOR:
        directory += b"\x00" * 64 + struct.pack("<HBBIII", 0, 0, 0, _NOSTREAM, _NOSTREAM, _NOSTREAM)
        directory += b"\x00" * 16 + struct.pack("<IQQIII", 0, 0, 0, 0, 0, 0)
    dir_start = place(bytes(directory))

    fat_count = 1
    while (len(sectors) + fat_count) > fat_count * (_SECTOR // 4):
        fat_count += 1
    fat_ids = list(range(len(sectors), len(sectors) + fat_count))
    fat += [_FATSECT] * fat_count
    fat += [_FREE] * (fat_count * (_SECTOR // 4) - len(fat))
    fat_bytes = struct.pack(f"<{len(fat)}I", *fat)
    for i in range(fat_count):
        sectors.append(fat_bytes[i * _SECTOR : (i + 1) * _SECTOR])

    header = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16
    header += struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\x00" * 6
    header += struct.pack(
        "<IIIIIIIII",
        0,
        fat_count,
        dir_start,
        0,
        _CUTOFF,
        *((minifat_start, minifat_count) if minifat else (_END, 0)),
        _END,
        0,
    )
    difat = fat_ids + [_FREE] * (109 - len(fat_ids))
    header += struct.pack("<109I", *difat)
    return header + b"".join(sectors)


def _props(header: bytes, longs=None, times=None) -> bytes:
    out = bytearray(header)
    for prop, value in (longs or {}).items():
        out += struct.pack("<HHI", 0x0003, prop, 0) + struct.pack("<iI", value, 0)
    for prop, value in (times or {}).items():
        ticks = int((value - dt.datetime(1601, 1, 1, tzinfo=dt.UTC)).total_seconds() * 10**7)
        out += struct.pack("<HHI", 0x0040, prop, 0) + struct.pack("<Q", ticks)
    return bytes(out)


def _unicode(prop: int, text: str) -> tuple[str, bytes]:
    return f"__substg1.0_{prop:04X}001F", text.encode("utf-16-le")


def msg_message(
    *,
    subject="",
    body="",
    html: bytes | None = None,
    sender=("", ""),
    recipients=(),
    attachments=(),
    sent: dt.datetime | None = None,
    header=32,
) -> dict:
    """The storage tree of an Outlook message; ``attachments`` holds (name, bytes) or
    (name, dict) for an embedded message built by this function with ``header=24``."""
    tree: dict = {}
    for prop, text in ((0x0037, subject), (0x1000, body), (0x0C1A, sender[0]), (0x5D01, sender[1])):
        if text:
            key, value = _unicode(prop, text)
            tree[key] = value
    if html is not None:
        tree["__substg1.0_10130102"] = html
    head = b"\x00" * 8 + struct.pack("<IIII", len(recipients), len(attachments), 0, 0)
    head = head + b"\x00" * 8 if header == 32 else head[:24]
    tree["__properties_version1.0"] = _props(head[:header], times={0x0039: sent} if sent else None)
    for i, (name, address, kind) in enumerate(recipients):
        recipient = dict([_unicode(0x3001, name), _unicode(0x39FE, address)])
        recipient["__properties_version1.0"] = _props(b"\x00" * 8, longs={0x0C15: kind})
        tree[f"__recip_version1.0_#{i:08X}"] = recipient
    for i, (name, payload) in enumerate(attachments):
        item = dict([_unicode(0x3707, name)])
        if isinstance(payload, dict):
            item["__substg1.0_3701000D"] = payload
        else:
            item["__substg1.0_37010102"] = payload
        item["__properties_version1.0"] = _props(b"\x00" * 8)
        tree[f"__attach_version1.0_#{i:08X}"] = item
    return tree


def msg(**kwargs) -> bytes:
    return compound_file(msg_message(**kwargs))


def eml(*, html=False, attachments=(), nested: EmailMessage | None = None, logo=False) -> bytes:
    message = EmailMessage()
    message["Subject"] = "AW: Verrechnungen Crypto"
    message["From"] = "Steuerbüro Huber <kanzlei@example.org>"
    message["To"] = "Christian <christian@example.net>"
    message["Cc"] = "buchhaltung@example.org"
    message["Date"] = "Mon, 14 Dec 2026 13:56:00 +0000"
    if html:
        message.set_content(
            "<html><body><p>Hallo Christian,</p><p>die Verluste aus 2025 werden "
            "verrechnet.</p><style>p{}</style></body></html>",
            subtype="html",
        )
    else:
        message.set_content("Hallo Christian,\n\ndie Verluste aus 2025 werden verrechnet.")
    if logo:
        message.add_alternative("<p>HTML <img src='cid:logo'></p>", subtype="html")
        message.get_payload()[1].add_related(
            b"\x89PNG", maintype="image", subtype="png", cid="<logo>"
        )
    for name, maintype, subtype, data in attachments:
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if nested is not None:
        message.add_attachment(nested, filename="Ursprung.eml")
    return message.as_bytes()


class EmlExtractionTests(SimpleTestCase):
    def test_headers_body_and_attachments_are_read(self):
        data = eml(
            attachments=[
                (
                    "Crypto_Angermeier.XLSX",
                    "application",
                    "octet-stream",
                    xlsx({"S": [["BTC", 0.25]]}),
                ),
                ("notiz.txt", "text", "plain", b"Steuer-ID folgt"),
                ("foto.jpg", "image", "jpeg", b"\xff\xd8\xff"),
            ]
        )
        text = extract(data, "application/octet-stream", "AW- Verrechnungen Crypto.EML")
        self.assertIn("Betreff: AW: Verrechnungen Crypto", text)
        self.assertIn("Von: Steuerbüro Huber <kanzlei@example.org>", text)
        self.assertIn("An: Christian <christian@example.net>", text)
        self.assertIn("Cc: buchhaltung@example.org", text)
        # Stored in UTC, shown in Europe/Berlin.
        self.assertIn("Datum: 14.12.2026 14:56", text)
        self.assertIn("die Verluste aus 2025 werden verrechnet.", text)
        self.assertIn("## Anhang: Crypto_Angermeier.XLSX", text)
        self.assertIn("BTC", text)
        self.assertIn("## Anhang: notiz.txt\n\nSteuer-ID folgt", text)
        self.assertIn("## Anhang: foto.jpg\n\n(Kein lesbarer Text", text)

    def test_content_type_alone_is_enough(self):
        self.assertIn("Betreff:", extract(eml(), "message/rfc822", "upload"))

    def test_html_only_body_becomes_text(self):
        text = extract(eml(html=True), "message/rfc822", "a.eml")
        self.assertIn("Hallo Christian,", text)
        self.assertNotIn("<p>", text)
        self.assertNotIn("p{}", text)

    def test_plain_part_wins_and_inline_logo_is_skipped(self):
        text = extract(eml(logo=True), "message/rfc822", "a.eml")
        self.assertIn("die Verluste aus 2025", text)
        self.assertNotIn("HTML", text)
        self.assertNotIn("## Anhang", text)

    def test_forwarded_mail_inside_the_mail_is_read(self):
        inner = EmailMessage()
        inner["Subject"] = "Verrechnungen Crypto"
        inner["From"] = "christian@example.net"
        inner.set_content("Bitte die Verluste prüfen.")
        text = extract(eml(nested=inner), "message/rfc822", "a.eml")
        self.assertIn("## Anhang: Ursprung.eml", text)
        self.assertIn("Betreff: Verrechnungen Crypto", text)
        self.assertIn("Bitte die Verluste prüfen.", text)

    def test_a_broken_attachment_does_not_hide_the_mail(self):
        data = eml(attachments=[("kaputt.pdf", "application", "pdf", b"%PDF-1.4 nonsense")])
        text = extract(data, "message/rfc822", "a.eml")
        self.assertIn("die Verluste aus 2025", text)
        self.assertIn("## Anhang: kaputt.pdf\n\n(Anhang nicht lesbar: pdf_unreadable)", text)

    def test_attachments_are_capped_with_a_note(self):
        many = [(f"n{i}.txt", "text", "plain", b"x") for i in range(mailfiles.MAX_ATTACHMENTS + 3)]
        text = extract(eml(attachments=many), "message/rfc822", "a.eml")
        self.assertEqual(text.count("## Anhang:"), mailfiles.MAX_ATTACHMENTS)
        self.assertIn("(Weitere 3 Anhänge nicht übernommen.)", text)

    def test_mails_nested_too_deep_are_named_not_read(self):
        inner = EmailMessage()
        inner["Subject"] = "Ebene 3"
        inner.set_content("Inhalt der dritten Ebene")
        for level in (2, 1):
            outer = EmailMessage()
            outer["Subject"] = f"Ebene {level}"
            outer.set_content("x")
            outer.add_attachment(inner, filename=f"e{level + 1}.eml")
            inner = outer
        text = extract(eml(nested=inner), "message/rfc822", "a.eml")
        self.assertIn("Betreff: Ebene 2", text)
        self.assertNotIn("Inhalt der dritten Ebene", text)
        self.assertIn("zu tief verschachtelt", text)

    def test_an_empty_file_is_unreadable(self):
        with self.assertRaises(ExtractionError) as caught:
            extract(b"", "message/rfc822", "leer.eml")
        self.assertEqual(caught.exception.reason, "mail_unreadable")


class MsgExtractionTests(SimpleTestCase):
    def test_outlook_message_is_read(self):
        inner = msg_message(subject="Verrechnungen Crypto", body="Bitte prüfen.", header=24)
        data = msg(
            subject="AW: Verrechnungen Crypto",
            body="Hallo Christian,\r\ndie Verluste werden verrechnet.",
            sender=("Steuerbüro Huber", "kanzlei@example.org"),
            recipients=[
                ("Christian", "christian@example.net", 1),
                ("Buchhaltung", "buchhaltung@example.org", 2),
                ("Geheim", "bcc@example.org", 3),
            ],
            attachments=[
                ("Crypto_Angermeier.XLSX", xlsx({"S": [["BTC", 0.25]]})),
                ("Ursprung", inner),
            ],
            sent=dt.datetime(2026, 12, 14, 13, 56, tzinfo=dt.UTC),
        )
        text = extract(data, "application/octet-stream", "AW Verrechnungen Crypto.MSG")
        self.assertIn("Betreff: AW: Verrechnungen Crypto", text)
        self.assertIn("Von: Steuerbüro Huber <kanzlei@example.org>", text)
        self.assertIn("An: Christian <christian@example.net>", text)
        self.assertIn("Cc: Buchhaltung <buchhaltung@example.org>", text)
        self.assertNotIn("bcc@example.org", text)
        self.assertIn("Datum: 14.12.2026 14:56", text)
        self.assertIn("die Verluste werden verrechnet.", text)
        self.assertIn("## Anhang: Crypto_Angermeier.XLSX", text)
        self.assertIn("BTC", text)
        self.assertIn("## Anhang: Ursprung\n\nBetreff: Verrechnungen Crypto", text)
        self.assertIn("Bitte prüfen.", text)

    def test_html_body_when_there_is_no_plain_body(self):
        data = msg(subject="x", html="<p>Grüße aus <b>Landshut</b></p>".encode())
        self.assertIn("Grüße aus Landshut", extract(data, "", "a.msg"))

    def test_large_attachment_outside_the_mini_stream(self):
        data = msg(subject="x", attachments=[("gross.txt", ("Zeile\n" * 2000).encode())])
        self.assertIn("## Anhang: gross.txt\n\nZeile", extract(data, "", "a.msg"))

    def test_a_file_that_is_no_outlook_message_is_unreadable(self):
        with self.assertRaises(ExtractionError) as caught:
            extract(b"not ole", "application/vnd.ms-outlook", "a.msg")
        self.assertEqual(caught.exception.reason, "mail_unreadable")

    def test_kind_by_name_before_type(self):
        self.assertEqual(mailfiles.kind("application/octet-stream", "A.EML"), "eml")
        self.assertEqual(mailfiles.kind("message/rfc822", "a.msg"), "msg")
        self.assertEqual(mailfiles.kind("application/vnd.ms-outlook", "upload"), "msg")
        self.assertEqual(mailfiles.kind("text/plain", "a.txt"), "")
        self.assertTrue(readable_by_code("", "a.eml"))
        self.assertTrue(readable_by_code(XLSX, "a"))
        self.assertFalse(readable_by_code("image/png", "a.png"))


class MailFileIndexTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storages = {
            "default": {
                "BACKEND": "django.core.files.storage.FileSystemStorage",
                "OPTIONS": {"location": tmp.name},
            },
            "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        }
        override = override_settings(STORAGES=storages)
        override.enable()
        self.addCleanup(override.disable)
        self.user = get_user_model().objects.create_user("christian")

    def upload(self, name, content_type, data, sha="a"):
        upload = Upload(
            sha256=sha * 64,
            original_name=name,
            content_type=content_type,
            size=len(data),
            uploaded_by=self.user,
        )
        upload.file.save(name, ContentFile(data), save=True)
        return upload

    def test_index_upload_reads_the_mail_and_its_attachments(self):
        data = eml(attachments=[("c.xlsx", "application", "octet-stream", xlsx({"S": [["ETH"]]}))])
        upload = self.upload("AW- Verrechnungen Crypto.eml", "message/rfc822", data)
        source = service.index_upload(upload, embed=False)
        self.assertEqual(source.status, Source.Status.KEYWORDS_ONLY)
        text = service.text_for(str(upload.urn))
        self.assertIn("Betreff: AW: Verrechnungen Crypto", text)
        self.assertIn("ETH", text)
        # The attachment is part of the mail file's text, not an upload of its own.
        self.assertEqual(Upload.objects.count(), 1)

    def test_command_reads_mail_files_that_were_stored_without_text(self):
        upload = self.upload("AW- Verrechnungen Crypto.eml", "application/octet-stream", eml())
        Source.objects.create(
            urn=str(upload.urn), kind="upload", title=upload.original_name, status="empty"
        )
        self.assertEqual([u.pk for u in service.reextract_candidates()], [upload.pk])
        out = io.StringIO()
        call_command("reextract_uploads", stdout=out)
        self.assertEqual(
            Source.objects.get(urn=str(upload.urn)).status, Source.Status.KEYWORDS_ONLY
        )
        self.assertIn("die Verluste aus 2025", service.text_for(str(upload.urn)))
        self.assertIn("1 uploads without text in a readable format, 1 indexed.", out.getvalue())
