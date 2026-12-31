"""Dated notes and document dates in a matter's timeline (ADR 0147)."""

from __future__ import annotations

from datetime import date, time, timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.audit.models import AuditEntry
from jeeves.context import matters as reading
from jeeves.context import service as context
from jeeves.context.models import MatterNote, Source
from jeeves.orchestration import matters, search
from jeeves.storage.service import store


class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.matter = matters.create("Oase StyleLine", by_user=self.user)
        self.page = reverse("web:matter", args=[self.matter.pk])

    def act(self, action, **data):
        return self.client.post(reverse("web:matter_action", args=[self.matter.pk, action]), data)

    def file(self, text, name="rechnung.txt"):
        upload, _ = store(SimpleUploadedFile(name, text.encode()), uploaded_by=self.user)
        context.index_upload(upload, embed=False)
        matters.attach(self.matter, str(upload.urn), by_user=self.user)
        return upload

    def timeline(self):
        return matters.timeline(matters.rows(self.matter), [], matters.notes(self.matter))


class NoteTests(Base):
    def test_note_is_added_edited_and_deleted_on_the_page(self):
        self.act(
            "notiz",
            **{
                "notiz-kind": "call",
                "notiz-day": "2026-09-03",
                "notiz-at": "14:30",
                "notiz-text": "Mit dem Markt telefoniert",
            },
        )
        note = MatterNote.objects.get()
        when = timezone.localtime(note.occurred_at)
        self.assertEqual((when.date(), when.time()), (date(2026, 9, 3), time(14, 30)))
        page = self.client.get(self.page)
        self.assertContains(page, "Mit dem Markt telefoniert")
        self.assertContains(page, "03.09.2026<span>14:30</span>")

        prefix = f"notiz-{note.pk}"
        edit = {
            "notiz": note.pk,
            f"{prefix}-kind": "action",
            f"{prefix}-day": "2026-09-04",
            f"{prefix}-at": "",
            f"{prefix}-text": "Becken ausgebaut",
        }
        self.act("notiz-aendern", **edit)
        note.refresh_from_db()
        self.assertEqual(
            (note.kind, note.text, note.has_time), ("action", "Becken ausgebaut", False)
        )
        self.assertEqual(timezone.localdate(note.occurred_at), date(2026, 9, 4))
        refused = self.act("notiz-aendern", **{**edit, f"{prefix}-text": ""})
        self.assertEqual(refused.status_code, 400)

        self.act("notiz-loeschen", notiz=note.pk)
        self.assertFalse(MatterNote.objects.exists())
        entries = AuditEntry.objects.filter(action__startswith="orchestration.matter_note_")
        self.assertEqual(entries.count(), 3)
        self.assertNotIn("Becken", str(list(entries.values_list("details", flat=True))))

    def test_a_note_of_another_matter_is_refused(self):
        other = matters.create("Anderer", by_user=self.user)
        note = matters.add_note(other, "x", day=date(2026, 9, 3), by_user=self.user)
        with self.assertRaises(matters.MatterError):
            matters.delete_note(self.matter, note.pk, by_user=self.user)
        self.act("notiz-loeschen", notiz=note.pk)
        self.assertTrue(MatterNote.objects.filter(pk=note.pk).exists())

    def test_skills_read_notes_in_order_and_search_finds_them(self):
        self.file("Rechnungsdatum: 31.08.2025")
        matters.add_note(
            self.matter, "Filiale angerufen", day=date(2025, 9, 1), kind="call", by_user=self.user
        )
        section = reading.prompt_section(str(self.matter.urn))
        self.assertIn('date="31.08.2025"', section)
        self.assertIn('<note kind="Telefonat" date="01.09.2025">\nFiliale angerufen', section)
        self.assertLess(section.index("<item"), section.index("<note"))
        found = search.search("Filiale", user=self.user).matters
        self.assertEqual([h.obj.pk for h in found], [self.matter.pk])


class DocumentDateTests(Base):
    def test_a_file_stands_at_the_date_of_its_document(self):
        dated = self.file("Rechnungsdatum: 31.08.2025", "a.txt")
        plain = self.file("Ohne Datum", "b.txt")
        matters.add_note(self.matter, "Angerufen", day=date(2025, 9, 1), by_user=self.user)
        entries = self.timeline()
        self.assertEqual(
            [e["item"].urn if e["type"] == "item" else "note" for e in entries],
            [str(plain.urn), "note", str(dated.urn)],
        )
        self.assertEqual([e["date_only"] for e in entries], [False, True, True])
        page = self.client.get(self.page)
        self.assertContains(page, '<div class="tl-when">31.08.2025</div>')
        self.assertContains(page, "hochgeladen am")

    def test_the_newest_file_for_a_skill_is_the_last_uploaded(self):
        first = self.file("Ohne Datum", "a.txt")
        last = self.file("Rechnungsdatum: 31.08.2025", "b.txt")
        type(first).objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        self.assertEqual(matters.files(self.matter)[0]["item"].urn, str(last.urn))

    def test_the_person_sets_and_clears_the_date_on_the_source_page(self):
        upload = self.file("Rechnungsdatum: 31.08.2025")
        url = reverse("web:source_action", args=[str(upload.urn), "datum"])
        self.client.post(url, {"date-day": "2025-08-01"})
        source = Source.objects.get(urn=str(upload.urn))
        self.assertEqual(
            (source.document_date, source.document_date_by), (date(2025, 8, 1), "person")
        )
        self.assertContains(
            self.client.get(reverse("web:source", args=[source.urn])),
            "01.08.2025 (Von dir gesetzt)",
        )
        self.client.post(url, {"date-day": ""})
        source.refresh_from_db()
        self.assertIsNone(source.document_date)
        self.assertFalse(self.timeline()[0]["date_only"])
        self.assertEqual(self.client.post(url, {"date-day": "quatsch"}).status_code, 400)
