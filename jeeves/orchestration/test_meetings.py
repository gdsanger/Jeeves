"""Meetings: preparation from linked sources, notes into follow-ups (ADR 0123)."""

from datetime import date, timedelta
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.audit.models import AuditEntry
from jeeves.connections.models import MailMessage, SentMail
from jeeves.connections.tools import sync_connection_tools
from jeeves.context.models import Matter, MatterItem
from jeeves.orchestration import meetings
from jeeves.orchestration.models import (
    CalendarEvent,
    Commitment,
    Meeting,
    MeetingPoint,
    SourceSync,
    Todo,
)

from .test_mail import MailBase

NOTES = """Kurz zum Stand
- Entscheidung: Relaunch geht am 1. März live
- Aufgabe: Angebot überarbeiten bis 15.1.2027
- Zusage: Zugangsdaten an Anna Maier schicken bis 10.1.2027
- Erwartet: Texte von @Anna Maier bis 20.1.2027
irgendwas ohne Marker
"""


def event(user, *, title="Abstimmung Website", private=False, days=1, hours=1, ext="e1"):
    start = timezone.now() + timedelta(days=days)
    return CalendarEvent.objects.create(
        source="m365",
        calendar="Kalender",
        external_id=ext,
        title=title,
        starts_at=start,
        ends_at=start + timedelta(hours=hours),
        private=private,
        on_behalf_of=user,
        last_seen_at=timezone.now(),
    )


class DraftTests(SimpleTestCase):
    def test_marked_lines_become_points_unmarked_lines_stay_notes(self):
        rows = meetings.draft_points(NOTES, today=date(2027, 1, 5))
        self.assertEqual(
            [(r["kind"], r["direction"]) for r in rows],
            [
                ("decision", ""),
                ("todo", ""),
                ("promise", Commitment.Direction.MINE),
                ("promise", Commitment.Direction.THEIRS),
            ],
        )
        self.assertEqual(rows[1]["due_on"], date(2027, 1, 15))
        self.assertEqual(rows[2]["who"], "Anna Maier")
        self.assertEqual(rows[3]["who"], "Anna Maier")
        self.assertIsNone(rows[0]["due_on"])

    def test_same_line_twice_is_one_point(self):
        rows = meetings.draft_points("A: Angebot\n- Aufgabe:  angebot ", today=date(2027, 1, 5))
        self.assertEqual(len(rows), 1)

    def test_date_without_year_rolls_into_next_year_when_long_past(self):
        rows = meetings.draft_points("Aufgabe: Bericht bis 10.1.", today=date(2026, 12, 20))
        self.assertEqual(rows[0]["due_on"], date(2027, 1, 10))
        self.assertIsNone(
            meetings.draft_points("Aufgabe: x bis 31.2.", today=date(2027, 1, 1))[0]["due_on"]
        )


class Base(MailBase):
    def setUp(self):
        super().setUp()
        self.matter = Matter.objects.create(title="Website Meier", on_behalf_of=self.user)
        self.event = event(self.user)


class LinkTests(Base):
    def test_only_the_persons_link_and_typed_contacts_count(self):
        meeting = meetings.link(
            self.event,
            by_user=self.user,
            matter=self.matter,
            contacts="anna@example.org, Anna Maier, anna@example.org",
        )
        self.assertEqual(meeting.contacts, ["anna@example.org", "Anna Maier"])
        self.assertEqual(meeting.title, "Abstimmung Website")
        again = meetings.link(self.event, by_user=self.user, contacts=["b@example.org"])
        self.assertEqual(again.pk, meeting.pk)
        self.assertIsNone(again.matter)
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.meeting_linked").exists())

    def test_a_link_needs_a_matter_or_a_contact(self):
        with self.assertRaises(meetings.MeetingError) as caught:
            meetings.link(self.event, by_user=self.user, contacts="  ")
        self.assertEqual(caught.exception.reason, "empty")

    def test_foreign_event_or_matter_is_refused(self):
        other = get_user_model().objects.create_user("other")
        with self.assertRaises(meetings.MeetingError):
            meetings.link(event(other, ext="x"), by_user=self.user, matter=self.matter)
        foreign = Matter.objects.create(title="fremd", on_behalf_of=other)
        with self.assertRaises(meetings.MeetingError):
            meetings.link(self.event, by_user=self.user, matter=foreign)

    def test_private_event_shows_no_inferred_contacts_or_preparation(self):
        private = event(self.user, title="Arzt", private=True, ext="p")
        rows = {r["event"].pk: r for r in meetings.upcoming(self.user)}
        self.assertFalse(rows[private.pk]["preparable"])
        self.assertIsNone(rows[private.pk]["meeting"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:meeting_link", args=[private.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.context["form"]["contacts"].value())
        self.assertEqual(page.context["form"].initial, {})
        self.assertFalse(Meeting.objects.exists())


class PreparationTests(Base):
    def test_linked_meeting_has_a_source_backed_preparation_page(self):
        now = timezone.now()
        mail = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="g1",
            subject="Texte für die Startseite",
            sender="anna@example.org",
            received_at=now - timedelta(days=2),
        )
        old = MailMessage.objects.create(
            mailbox=self.mailbox,
            graph_id="g2",
            subject="Altes Angebot",
            sender="anna@example.org",
            received_at=now - timedelta(days=45),
        )
        MailMessage.objects.create(
            mailbox=self.mailbox, graph_id="g3", subject="Fremd", sender="x@example.org"
        )
        SentMail.objects.create(
            mailbox=self.mailbox,
            graph_id="s1",
            subject="Zugang",
            recipient="anna@example.org",
            sent_at=now - timedelta(days=1),
        )
        promise = Commitment.objects.create(
            direction=Commitment.Direction.MINE,
            what="Logo liefern",
            counterparty="Anna Maier",
            due_on=timezone.localdate() - timedelta(days=1),
            status=Commitment.Status.CONFIRMED,
            matter=self.matter,
            on_behalf_of=self.user,
        )
        todo = Todo.objects.create(text="Impressum", title="Impressum", on_behalf_of=self.user)
        MatterItem.objects.create(
            matter=self.matter,
            urn=str(todo.urn),
            state=MatterItem.State.ATTACHED,
            via="person",
        )
        earlier = meetings.link(
            event(self.user, days=-7, ext="old"), by_user=self.user, matter=self.matter
        )
        meetings.save_notes(earlier, "Entscheidung: Farbe Blau", by_user=self.user)
        meetings.take(earlier.points.get(), by_user=self.user)
        SourceSync.objects.create(
            kind=SourceSync.Kind.CALENDAR,
            key="m365|Kalender",
            label="M365 · Kalender",
            last_attempt_at=now,
            last_success_at=now,
        )
        meeting = meetings.link(
            self.event, by_user=self.user, matter=self.matter, contacts="anna@example.org"
        )
        prep = meetings.preparation(meeting)
        titles = [c["title"] for c in prep["communication"]]
        self.assertEqual(titles, ["Zugang", "Texte für die Startseite", "Altes Angebot"])
        self.assertTrue(prep["communication"][2]["old"])
        self.assertEqual(prep["communication"][1]["path"], reverse("web:source", args=[mail.urn]))
        self.assertNotIn("Fremd", titles)
        self.assertEqual([p["commitment"] for p in prep["promises"]], [promise])
        self.assertTrue(prep["promises"][0]["overdue"])
        self.assertEqual([i["title"] for i in prep["issues"]], ["Impressum"])
        self.assertEqual([d["point"].text for d in prep["decisions"]], ["Farbe Blau"])
        self.assertEqual(prep["calendar"][0]["state"], "fresh")
        self.assertIsNotNone(old)

        self.client.force_login(self.user)
        page = self.client.get(reverse("web:meeting", args=[meeting.pk]))
        self.assertContains(page, "Texte für die Startseite")
        self.assertContains(page, "Logo liefern")
        self.assertContains(page, "Farbe Blau")
        self.assertContains(page, reverse("web:todo", args=[todo.pk]))

    def test_foreign_meeting_is_404(self):
        other = get_user_model().objects.create_user("other")
        meeting = meetings.link(event(other, ext="o"), by_user=other, contacts="a@example.org")
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("web:meeting", args=[meeting.pk])).status_code, 404
        )


class NotesTests(Base):
    def setUp(self):
        super().setUp()
        self.meeting = meetings.link(
            self.event, by_user=self.user, matter=self.matter, contacts="anna@example.org"
        )

    def test_reprocessing_notes_cannot_create_duplicate_tasks(self):
        meetings.save_notes(self.meeting, NOTES, by_user=self.user)
        point = self.meeting.points.get(kind=MeetingPoint.Kind.TODO)
        meetings.take(point, by_user=self.user)
        meetings.take(point, by_user=self.user)
        self.assertEqual(Todo.objects.count(), 1)
        result = meetings.save_notes(self.meeting, NOTES + "\nAufgabe: Neu", by_user=self.user)
        self.assertEqual(result["created"], 1)
        point.refresh_from_db()
        self.assertEqual(point.status, MeetingPoint.Status.TAKEN)
        self.assertEqual(self.meeting.points.filter(kind=MeetingPoint.Kind.TODO).count(), 2)
        meetings.take(point, by_user=self.user)
        self.assertEqual(Todo.objects.count(), 1)
        todo = Todo.objects.get()
        self.assertEqual(todo.due_on, date(2027, 1, 15))
        self.assertTrue(
            self.matter.items.filter(urn=str(todo.urn), state=MatterItem.State.ATTACHED).exists()
        )

    def test_vanished_drafts_go_taken_and_dismissed_points_stay(self):
        meetings.save_notes(self.meeting, NOTES, by_user=self.user)
        decision = self.meeting.points.get(kind=MeetingPoint.Kind.DECISION)
        meetings.dismiss(decision, by_user=self.user)
        result = meetings.save_notes(self.meeting, "", by_user=self.user)
        self.assertEqual(result["removed"], 3)
        self.assertEqual(list(self.meeting.points.all()), [decision])
        meetings.save_notes(self.meeting, NOTES, by_user=self.user)
        decision.refresh_from_db()
        self.assertEqual(decision.status, MeetingPoint.Status.DISMISSED)

    def test_promise_needs_a_who_and_goes_through_commitments(self):
        meetings.save_notes(self.meeting, "Zusage: Angebot schicken", by_user=self.user)
        point = self.meeting.points.get()
        with self.assertRaises(meetings.MeetingError):
            meetings.take(point, by_user=self.user)
        meetings.take(point, by_user=self.user, counterparty="Anna")
        commitment = Commitment.objects.get()
        self.assertEqual(commitment.counterparty, "Anna")
        self.assertEqual(commitment.source_urn, str(self.meeting.urn))
        self.assertEqual(commitment.matter, self.matter)
        self.assertEqual(commitment.events.count(), 1)

    def test_transcript_is_read_by_code(self):
        vtt = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Anna>Aufgabe: Texte liefern\n"
        upload = SimpleUploadedFile("call.vtt", vtt, content_type="text/vtt")
        urn, text = meetings.read_transcript(upload, by_user=self.user)
        self.assertTrue(urn.startswith("jeeves:upload:"))
        self.assertIn("Texte liefern", text)
        with self.assertRaises(meetings.MeetingError):
            meetings.read_transcript(SimpleUploadedFile("x.pdf", b"%PDF"), by_user=self.user)

    def test_notes_page_flow(self):
        self.client.force_login(self.user)
        url = reverse("web:meeting_notes", args=[self.meeting.pk])
        response = self.client.post(url, {"notes": NOTES})
        self.assertEqual(response.status_code, 302)
        point = self.meeting.points.get(kind=MeetingPoint.Kind.TODO)
        take = reverse("web:meeting_point", args=[self.meeting.pk, point.pk, "uebernehmen"])
        self.client.post(take)
        self.client.post(take)
        self.assertEqual(Todo.objects.count(), 1)
        self.client.post(url, {"notes": NOTES})
        self.assertEqual(Todo.objects.count(), 1)
        bad = self.client.post(
            url, {"transcript": SimpleUploadedFile("x.exe", BytesIO(b"MZ").read())}
        )
        self.assertEqual(bad.status_code, 400)


class MailTests(Base):
    def setUp(self):
        super().setUp()
        sync_connection_tools(self.conn, on_behalf_of=self.user)
        self.meeting = meetings.link(
            self.event, by_user=self.user, matter=self.matter, contacts="anna@example.org, Anna"
        )
        meetings.save_notes(self.meeting, NOTES, by_user=self.user)
        meetings.take(self.meeting.points.get(kind=MeetingPoint.Kind.DECISION), by_user=self.user)

    def test_draft_is_built_from_taken_points_only(self):
        draft = meetings.mail_draft(self.meeting)
        self.assertIn("- Relaunch geht am 1. März live", draft["text"])
        self.assertNotIn("Angebot überarbeiten", draft["text"])
        self.assertEqual(draft["recipients"], ["anna@example.org"])
        self.assertTrue(draft["subject"].startswith("Ergebnisse: Abstimmung Website"))

    def test_sending_a_draft_still_requires_the_normal_approval(self):
        proposal = meetings.propose_mail(
            self.meeting,
            by_user=self.user,
            to="anna@example.org",
            subject="Ergebnisse",
            text="Hallo Anna",
            sender="ca@example.org",
        )
        self.assertEqual(proposal.status, Proposal.Status.PENDING)
        self.assertEqual(proposal.category, "C")
        self.assertEqual(proposal.actions[0]["arguments"]["to"], "anna@example.org")
        self.assertFalse(proposal.executions.exists())
        with self.assertRaises(meetings.MeetingError):
            meetings.propose_mail(
                self.meeting,
                by_user=self.user,
                to="fremd@example.org",
                subject="x",
                text="y",
                sender="ca@example.org",
            )

    def test_mail_view_redirects_to_the_proposal(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("web:meeting_mail", args=[self.meeting.pk]),
            {
                "to": "anna@example.org",
                "mailbox": str(self.mailbox.pk),
                "subject": "Ergebnisse",
                "text": "Hallo",
            },
        )
        proposal = Proposal.objects.get()
        self.assertRedirects(
            response, reverse("web:proposal", args=[proposal.pk]), fetch_redirect_response=False
        )
        refused = self.client.post(
            reverse("web:meeting_mail", args=[self.meeting.pk]),
            {"to": "boese@example.org", "subject": "x", "text": "y"},
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(Proposal.objects.count(), 1)
