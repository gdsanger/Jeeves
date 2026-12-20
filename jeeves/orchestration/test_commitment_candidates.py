"""Candidate promises from mail (ADR 0120), with the German pilot set."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.urls import reverse

from jeeves.agents.tests import SequenceProvider
from jeeves.ai.providers import override_provider
from jeeves.approvals.models import Proposal
from jeeves.connections.models import MailMessage, SentMail
from jeeves.orchestration import (
    briefing,
    commitment_candidates,
    commitment_dates,
    jobs,
)
from jeeves.orchestration.models import Commitment, CommitmentCandidate, Task
from jeeves.skills.definition import load as load_skill

from .test_follow_ups import BERLIN
from .test_mail import MailBase

PILOT = json.loads(
    (Path(__file__).parent / "pilot" / "commitments_de.json").read_text(encoding="utf-8")
)


def envelope(commitments, status="ok"):
    return json.dumps(
        {
            "status": status,
            "result": {"commitments": commitments},
            "confidence": 0.8,
            "reasoning": "",
            "title": "Zusagen",
        }
    )


def promise(direction, quote, *, responsible=None, who="", when="", uncertain=False, why=""):
    return {
        "direction": direction,
        "responsible": responsible or ("christian" if direction == "mine" else "counterparty"),
        "counterparty": who,
        "what": quote[:60],
        "quote": quote,
        "date_expression": when,
        "uncertain": uncertain,
        "uncertainty": why,
    }


# What a correct model returns for each pilot message.
GOOD = {
    "bis-freitag": [
        promise(
            "mine",
            PILOT["messages"][0]["expected"][0]["quote"],
            who="Sarah Maier",
            when="bis Freitag",
        )
    ],
    "demnaechst": [
        promise(
            "theirs",
            "die Unterlagen zur Abnahme schicke ich Ihnen demnächst.",
            who="Huber",
            when="demnächst",
        )
    ],
    "negation": [],
    "weitergeleitet": [
        promise(
            "theirs",
            "Ich liefere die Teile bis zum 15.01.2027.",
            responsible="third_party",
            who="Lieferant Huber",
            when="bis zum 15.01.2027",
            uncertain=True,
            why="aus weitergeleitetem Text",
        )
    ],
    "wiederholtes-zitat": [
        promise(
            "theirs",
            "die Unterlagen zur Abnahme schicke ich Ihnen demnächst.",
            who="Huber",
            when="demnächst",
            uncertain=True,
            why="steht nur im Zitat",
        )
    ],
}


class DateTests(MailBase):
    def test_relative_words_count_from_the_mail_in_berlin(self):
        monday = datetime(2026, 12, 14, 23, 30, tzinfo=BERLIN)
        cases = {
            "bis Freitag": (date(2026, 12, 18), "resolved"),
            "morgen": (date(2026, 12, 15), "resolved"),
            "übermorgen": (date(2026, 12, 16), "resolved"),
            "heute": (date(2026, 12, 14), "resolved"),
            "in zwei Wochen": (date(2026, 12, 28), "resolved"),
            "Ende der Woche": (date(2026, 12, 18), "resolved"),
            "Ende nächster Woche": (date(2026, 12, 25), "resolved"),
            "bis Monatsende": (date(2026, 12, 31), "resolved"),
            "am 5.1.": (date(2027, 1, 5), "resolved"),
            "bis 24.12.2026": (date(2026, 12, 24), "resolved"),
            "demnächst": (None, "ambiguous"),
            "nächste Woche": (None, "ambiguous"),
            "bis Montag": (None, "ambiguous"),  # written on a Monday: today or next week?
            "am 31.2.": (None, "ambiguous"),
            "": (None, "none"),
        }
        for words, expected in cases.items():
            self.assertEqual(commitment_dates.resolve(words, monday), expected, words)

    def test_late_evening_utc_is_already_the_next_day_in_berlin(self):
        utc = datetime(2026, 12, 17, 23, 30, tzinfo=UTC)  # 18.12. 00:30 in Berlin
        self.assertEqual(commitment_dates.resolve("morgen", utc), (date(2026, 12, 19), "resolved"))


class CandidateTests(MailBase):
    def setUp(self):
        super().setUp()
        self.texts = {}
        self.sources = {}
        for message in PILOT["messages"]:
            when = datetime.fromisoformat(message["date"])
            if message["kind"] == "sent_mail":
                obj = SentMail.objects.create(
                    mailbox=self.mailbox,
                    graph_id=message["key"],
                    conversation_id=message["conversation"],
                    subject="Angebot",
                    recipient="sarah@example.org",
                    recipient_name="Sarah Maier",
                    to_count=1,
                    sent_at=when,
                    excerpt=message["text"],
                    status=SentMail.Status.IGNORED,
                )
            else:
                obj = MailMessage.objects.create(
                    mailbox=self.mailbox,
                    graph_id=message["key"],
                    conversation_id=message["conversation"],
                    subject="Betreff",
                    sender=message["sender"],
                    received_at=when,
                )
                self.texts[str(obj.urn)] = message["text"]
            self.sources[message["key"]] = str(obj.urn)
        self.text_for = mock.patch(
            "jeeves.context.service.text_for",
            side_effect=lambda urn, **kw: self.texts.get(str(urn), ""),
        )
        self.text_for.start()
        self.client.force_login(self.user)

    def tearDown(self):
        self.text_for.stop()
        super().tearDown()

    def extract(self, key, answer):
        with mock.patch("jeeves.orchestration.service.async_task"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    reverse("web:commitment_extract"), {"source_urn": self.sources[key]}
                )
        self.assertEqual(response.status_code, 302)
        task = Task.objects.filter(origin_urn=self.sources[key]).latest("pk")
        self.assertEqual(task.followup, Task.Followup.EXTRACT_COMMITMENTS)
        provider = SequenceProvider([envelope(answer)])
        with override_provider("anthropic", provider):
            jobs.run_task(task.pk)
        return provider

    def run_pilot(self, answers):
        for message in PILOT["messages"]:
            self.extract(message["key"], answers[message["key"]])

    def labels(self):
        return [
            {"source_urn": self.sources[m["key"]], "expected": m["expected"]}
            for m in PILOT["messages"]
        ]

    def test_the_pilot_set_with_a_correct_model(self):
        self.run_pilot(GOOD)
        friday = CommitmentCandidate.objects.get(source_urn=self.sources["bis-freitag"])
        self.assertEqual(friday.due_on, date(2026, 12, 18))
        self.assertEqual(friday.date_state, "resolved")
        self.assertTrue(friday.quote_found)
        self.assertEqual(friday.review_reasons, [])
        soon = CommitmentCandidate.objects.get(source_urn=self.sources["demnaechst"])
        self.assertEqual((soon.due_on, soon.review_reasons), (None, ["date"]))
        forwarded = CommitmentCandidate.objects.get(source_urn=self.sources["weitergeleitet"])
        self.assertEqual(forwarded.due_on, date(2027, 1, 15))
        self.assertEqual(forwarded.review_reasons, ["party", "uncertain"])
        # The negation gives nothing, the repeated quote nothing new.
        self.assertFalse(
            CommitmentCandidate.objects.filter(source_urn=self.sources["negation"]).exists()
        )
        self.assertFalse(
            CommitmentCandidate.objects.filter(
                source_urn=self.sources["wiederholtes-zitat"]
            ).exists()
        )
        self.assertEqual(CommitmentCandidate.objects.count(), 3)
        report = commitment_candidates.pilot_report(self.labels(), self.user)
        self.assertEqual((report["matched"], report["missed"], report["incorrect"]), (3, [], []))

    def test_missed_and_incorrect_suggestions_are_reported(self):
        wrong = dict(GOOD)
        wrong["bis-freitag"] = []  # missed
        wrong["negation"] = [
            promise(
                "theirs", "bis Freitag schaffe ich die Freigabe leider nicht", when="bis Freitag"
            )
        ]  # incorrect
        self.run_pilot(wrong)
        report = commitment_candidates.pilot_report(self.labels(), self.user)
        self.assertEqual(report["matched"], 2)
        self.assertEqual([m["source_urn"] for m in report["missed"]], [self.sources["bis-freitag"]])
        self.assertEqual([m["source_urn"] for m in report["incorrect"]], [self.sources["negation"]])
        path = Path(self.tmp.name) / "labels.json"
        path.write_text(json.dumps(self.labels()), encoding="utf-8")
        out = StringIO()
        call_command("commitment_pilot", str(path), stdout=out)
        self.assertIn("matched 2, missed 1, incorrect 1", out.getvalue())

    def test_processing_the_same_mail_twice_adds_nothing(self):
        self.extract("bis-freitag", GOOD["bis-freitag"])
        self.extract("bis-freitag", GOOD["bis-freitag"])
        self.assertEqual(CommitmentCandidate.objects.count(), 1)

    def test_a_quote_not_in_the_mail_is_flagged(self):
        self.extract(
            "negation", [promise("mine", "Ich rufe morgen an.", who="Weber", when="morgen")]
        )
        candidate = CommitmentCandidate.objects.get()
        self.assertFalse(candidate.quote_found)
        self.assertIn("quote", candidate.review_reasons)

    def test_the_sent_mail_reaches_the_skill_in_its_own_section(self):
        provider = self.extract("bis-freitag", [])
        message = provider.requests[0].messages[0].content
        self.assertIn("<sent_mail>", message)
        self.assertIn("bis Freitag", message)
        self.assertIn("14.12.2026", message)

    def test_unreviewed_suggestions_create_nothing(self):
        self.run_pilot(GOOD)
        self.assertFalse(Commitment.objects.exists())
        self.assertFalse(Proposal.objects.exists())
        self.assertEqual(
            Task.objects.exclude(followup=Task.Followup.EXTRACT_COMMITMENTS).count(), 0
        )
        for day in (date(2026, 12, 18), date(2027, 1, 15)):
            self.assertEqual(briefing.compose(self.user, today=day)["commitments"], [])

    def test_every_suggestion_opens_its_source(self):
        self.run_pilot(GOOD)
        page = self.client.get(reverse("web:commitments"))
        for candidate in CommitmentCandidate.objects.all():
            self.assertContains(page, candidate.source_path)
        mail = CommitmentCandidate.objects.get(source_urn=self.sources["demnaechst"])
        self.assertEqual(mail.source_path, reverse("web:source", args=[mail.source_urn]))
        sent = CommitmentCandidate.objects.get(source_urn=self.sources["bis-freitag"])
        self.assertTrue(sent.source_path.endswith(f"#gesendet-{sent.source_urn.split(':')[-1]}"))

    def test_confirm_edit_link_and_dismiss(self):
        self.run_pilot(GOOD)
        friday = CommitmentCandidate.objects.get(source_urn=self.sources["bis-freitag"])
        self.client.post(reverse("web:commitment_candidate", args=[friday.pk, "uebernehmen"]))
        friday.refresh_from_db()
        self.assertEqual(friday.status, CommitmentCandidate.Status.CONFIRMED)
        commitment = friday.commitment
        self.assertEqual(
            (commitment.direction, commitment.due_on, commitment.status, commitment.source_urn),
            ("mine", date(2026, 12, 18), Commitment.Status.CONFIRMED, friday.source_urn),
        )
        soon = CommitmentCandidate.objects.get(source_urn=self.sources["demnaechst"])
        self.client.post(
            reverse("web:commitment_candidate", args=[soon.pk, "aendern"]),
            {
                "direction": "theirs",
                "what": "Unterlagen Abnahme",
                "counterparty": "Huber",
                "due_on": "2026-12-23",
            },
        )
        soon.refresh_from_db()
        self.assertEqual(soon.status, CommitmentCandidate.Status.EDITED)
        self.assertEqual(soon.commitment.due_on, date(2026, 12, 23))
        forwarded = CommitmentCandidate.objects.get(source_urn=self.sources["weitergeleitet"])
        self.client.post(
            reverse("web:commitment_candidate", args=[forwarded.pk, "verknuepfen"]),
            {"commitment": soon.commitment.pk},
        )
        forwarded.refresh_from_db()
        self.assertEqual(forwarded.status, CommitmentCandidate.Status.LINKED)
        self.assertEqual(Commitment.objects.count(), 2)
        pilot = commitment_candidates.pilot(self.user)
        self.assertEqual((pilot["confirmed"], pilot["edited"], pilot["linked"]), (1, 1, 1))
        self.assertEqual(pilot["acceptance"], 50)
        # Decided once.
        response = self.client.post(
            reverse("web:commitment_candidate", args=[friday.pk, "verwerfen"])
        )
        self.assertEqual(response.status_code, 302)
        friday.refresh_from_db()
        self.assertEqual(friday.status, CommitmentCandidate.Status.CONFIRMED)

    def test_the_skill_writes_nothing(self):
        skill = load_skill("extract-commitments")
        self.assertFalse(skill.actions)
