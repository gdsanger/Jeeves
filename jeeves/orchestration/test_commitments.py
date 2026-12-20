"""Promises tracked by hand (ADR 0119)."""

from __future__ import annotations

from datetime import date, datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.connections.models import SentMail
from jeeves.context.models import Matter
from jeeves.orchestration import briefing, commitments, follow_ups
from jeeves.orchestration.models import Commitment, CommitmentEvent, Todo

from .test_follow_ups import BERLIN
from .test_follow_ups import Base as FollowUpBase

FRIDAY = date(2026, 12, 18)
MONDAY = date(2026, 12, 21)


class CommitmentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.matter = Matter.objects.create(title="Website Meier", on_behalf_of=self.user)
        self.client.force_login(self.user)

    def due_titles(self, day):
        return [row["title"] for row in briefing.compose(self.user, today=day)["commitments"]]

    def test_a_friday_promise_from_a_matter_moved_to_monday_and_completed(self):
        response = self.client.post(
            reverse("web:commitments"),
            {
                "direction": "mine",
                "what": "Angebot schicken",
                "counterparty": "Sarah Maier",
                "due_on": FRIDAY.isoformat(),
                "confirmed": "1",
                "matter": self.matter.pk,
            },
        )
        self.assertRedirects(
            response, reverse("web:matter", args=[self.matter.pk]), fetch_redirect_response=False
        )
        promise = Commitment.objects.get()
        self.assertEqual(promise.matter, self.matter)
        self.assertEqual(promise.status, Commitment.Status.CONFIRMED)
        self.assertEqual(promise.source_urn, str(self.matter.urn))
        self.assertEqual(self.due_titles(FRIDAY), ["Angebot schicken"])

        self.client.post(
            reverse("web:commitment_action", args=[promise.pk, "verschieben"]),
            {"due_on": MONDAY.isoformat()},
        )
        promise.refresh_from_db()
        self.assertEqual(promise.due_on, MONDAY)
        self.assertEqual(self.due_titles(FRIDAY), [])
        self.assertEqual(self.due_titles(date(2026, 12, 19)), [])
        self.assertEqual(self.due_titles(MONDAY), ["Angebot schicken"])  # once, on Monday

        self.client.post(reverse("web:commitment_action", args=[promise.pk, "erfuellt"]))
        promise.refresh_from_db()
        self.assertEqual(promise.status, Commitment.Status.DONE)
        self.assertIsNotNone(promise.closed_at)
        self.assertEqual(self.due_titles(MONDAY), [])
        self.assertEqual(self.due_titles(date(2026, 12, 22)), [])
        actions = list(promise.events.values_list("action", flat=True))
        self.assertEqual(actions, ["created", "rescheduled", "done"])
        moved = promise.events.get(action="rescheduled")
        self.assertEqual((moved.from_due, moved.to_due), (FRIDAY, MONDAY))
        page = self.client.get(reverse("web:matter", args=[self.matter.pk]))
        self.assertContains(page, "Angebot schicken")

    def test_overdue_promises_stay_in_the_briefing_until_closed(self):
        promise = commitments.create(
            by_user=self.user,
            direction="theirs",
            what="Unterlagen von Herrn Huber",
            counterparty="Huber",
            due_on=FRIDAY,
        )
        content = briefing.compose(self.user, today=MONDAY)
        self.assertTrue(content["commitments"][0]["overdue"])
        self.assertIn("Zusage", content["headline"])
        self.assertIn("überfällig seit 18.12.", briefing.text(content))
        commitments.cancel(promise, by_user=self.user)
        self.assertEqual(self.due_titles(MONDAY), [])

    def test_undated_and_unconfirmed_promises_go_to_review_not_to_the_briefing(self):
        commitments.create(by_user=self.user, direction="mine", what="Ohne Datum", counterparty="A")
        unconfirmed = commitments.create(
            by_user=self.user,
            direction="mine",
            what="Vielleicht",
            counterparty="B",
            due_on=FRIDAY,
            confirmed=False,
        )
        lists = commitments.lists(self.user)
        self.assertEqual({c.what for c in lists["review"]}, {"Ohne Datum", "Vielleicht"})
        self.assertEqual(lists["mine"], [])
        self.assertEqual(self.due_titles(FRIDAY), [])
        commitments.confirm(unconfirmed, by_user=self.user)
        self.assertEqual(self.due_titles(FRIDAY), ["Vielleicht"])
        page = self.client.get(reverse("web:commitments"))
        self.assertContains(page, "Von mir zugesagt")
        self.assertContains(page, "Warte auf andere")
        self.assertContains(page, "Ohne Datum")

    def test_lists_by_direction(self):
        commitments.create(
            by_user=self.user, direction="mine", what="Mein", counterparty="A", due_on=FRIDAY
        )
        commitments.create(
            by_user=self.user, direction="theirs", what="Dein", counterparty="B", due_on=FRIDAY
        )
        lists = commitments.lists(self.user)
        self.assertEqual([c.what for c in lists["mine"]], ["Mein"])
        self.assertEqual([c.what for c in lists["theirs"]], ["Dein"])

    def test_cancel_and_reopen_with_history(self):
        promise = commitments.create(
            by_user=self.user, direction="mine", what="X", counterparty="A", due_on=FRIDAY
        )
        commitments.cancel(promise, by_user=self.user, note="hat sich erledigt")
        promise = commitments.reopen(Commitment.objects.get(), by_user=self.user)
        self.assertEqual(promise.status, Commitment.Status.CONFIRMED)
        self.assertIsNone(promise.closed_at)
        with self.assertRaises(commitments.CommitmentError):
            commitments.reopen(promise, by_user=self.user)
        self.assertEqual(
            list(CommitmentEvent.objects.values_list("action", "from_status", "to_status")),
            [
                ("created", "", "confirmed"),
                ("cancelled", "confirmed", "cancelled"),
                ("reopened", "cancelled", "confirmed"),
            ],
        )

    def test_my_next_step_is_a_todo(self):
        promise = commitments.create(
            by_user=self.user, direction="mine", what="Angebot", counterparty="Sarah", due_on=FRIDAY
        )
        with mock.patch("jeeves.orchestration.todos.qualify"):
            todo = commitments.to_todo(promise, by_user=self.user)
            again = commitments.to_todo(Commitment.objects.get(), by_user=self.user)
        self.assertEqual(todo.pk, again.pk)
        self.assertEqual(Todo.objects.count(), 1)
        self.assertEqual(todo.due_on, FRIDAY)
        self.assertIn("Sarah", todo.text)

    def test_only_own_commitments_and_matters(self):
        other = get_user_model().objects.create_user("fremd")
        foreign = commitments.create(by_user=other, direction="mine", what="X", counterparty="A")
        self.assertEqual(
            self.client.get(reverse("web:commitment", args=[foreign.pk])).status_code, 404
        )
        matter = Matter.objects.create(title="fremd", on_behalf_of=other)
        with self.assertRaises(commitments.CommitmentError):
            commitments.create(
                by_user=self.user, direction="mine", what="X", counterparty="A", matter=matter
            )

    def test_an_incomplete_promise_is_refused(self):
        self.client.post(reverse("web:commitments"), {"direction": "mine", "what": "X"})
        self.assertFalse(Commitment.objects.exists())


class CommitmentFollowUpTests(FollowUpBase):
    """A sent mail that is followed up is not reminded of twice; a reply fulfils nothing."""

    def test_a_reply_alone_does_not_fulfil_a_promise(self):
        sent = self.record(self.sent())
        self.assertEqual(sent.status, SentMail.Status.WATCHING)
        promise = commitments.create(
            by_user=self.user,
            direction="theirs",
            what="Angebot von Sarah",
            counterparty="Sarah Maier",
            due_on=FRIDAY,
            sent_mail=sent,
            source_urn=f"jeeves:sentmail:{sent.pk}",
        )
        # While the mail is followed up, the briefing leaves the promise out.
        self.assertEqual(commitments.due(self.user, FRIDAY), [])
        answer = self.mail(
            graph_id="a1",
            conversation_id="conv-1",
            sender="sarah@example.org",
            subject="AW: Angebot Website",
            received_at=datetime(2026, 12, 8, 9, 0, tzinfo=BERLIN),
        )
        self.assertEqual(follow_ups.mail_arrived(answer), 1)
        sent.refresh_from_db()
        promise.refresh_from_db()
        self.assertEqual(sent.status, SentMail.Status.ANSWERED)
        self.assertEqual(promise.status, Commitment.Status.CONFIRMED)
        # Now the promise itself is due in the briefing.
        self.assertEqual(commitments.due(self.user, FRIDAY), [promise])
