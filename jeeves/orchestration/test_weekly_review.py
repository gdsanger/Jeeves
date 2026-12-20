"""The weekly business review (ADR 0126)."""

from datetime import date, datetime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.approvals.models import Proposal
from jeeves.context.models import Entity, EntityIdentifier
from jeeves.orchestration import commitments, entities, support, weekly_review
from jeeves.orchestration.models import (
    CommitmentEvent,
    Notice,
    SourceSync,
    SupportCase,
    WeeklyReview,
)

# Monday 7 Dec 2026 to Monday 14 Dec 2026 (Berlin); "now" is Wednesday 16 Dec.
WEEK = weekly_review.Week(date(2026, 12, 7), date(2026, 12, 14))


def at(day: int, hour: int = 10) -> datetime:
    return timezone.make_aware(datetime(2026, 12, day, hour))


NOW = at(16)


class Base(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.clock = mock.patch("django.utils.timezone.now", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def sync(self, key, when=None):
        SourceSync.objects.update_or_create(
            kind="watch",
            key=key,
            defaults={"label": key, "last_attempt_at": when or NOW, "last_success_at": when or NOW},
        )

    def notice(self, source, key, first, resolved=None, **data):
        notice = Notice.objects.create(
            source=source,
            key=key,
            title=f"{source} {key}",
            data=data,
            on_behalf_of=self.user,
            last_seen_at=NOW,
        )
        Notice.objects.filter(pk=notice.pk).update(first_seen_at=first, resolved_at=resolved)
        return notice

    def proposal(self, created, decided=None, title="P"):
        proposal = Proposal.objects.create(
            skill="s",
            run_urn="jeeves:task:1",
            category="C",
            status="executed" if decided else "pending",
            title=title,
            actions=[],
            fingerprint="f",
            on_behalf_of=self.user,
            decided_by=self.user if decided else None,
            decided_at=decided,
        )
        Proposal.objects.filter(pk=proposal.pk).update(created_at=created)
        return proposal

    def case(self, created, **fields):
        case = SupportCase.objects.create(on_behalf_of=self.user, request_text="x", **fields)
        SupportCase.objects.filter(pk=case.pk).update(created_at=created)
        case.refresh_from_db()
        return case

    def totals(self, week=WEEK):
        return weekly_review.totals(weekly_review.compute(self.user, week))


class FigureTests(Base):
    def test_waiting_time_and_open_approvals_at_the_end_of_the_week(self):
        self.proposal(at(8), at(8, 14))  # 4 h
        self.proposal(at(9), at(9, 12))  # 2 h
        self.proposal(at(10), at(15))  # decided after the week: open at its end
        self.proposal(at(15))  # created after the week: not counted
        figures = weekly_review.compute(self.user, WEEK)
        self.assertEqual(figures["approvals"]["decided"], 2)
        self.assertEqual(figures["approvals"]["median_hours"], 3.0)
        self.assertEqual(figures["approvals"]["open_at_end"], 1)

    def test_missing_kigis_sync_is_unavailable_and_gives_no_figures(self):
        self.notice(
            "kigis-invoices", "r1", at(1), due="2026-12-01", open_amount="10", currency="EUR"
        )
        figures = weekly_review.compute(self.user, WEEK)
        self.assertFalse(figures["invoices"]["available"])
        self.assertIsNone(self.totals()["invoices_overdue"])
        source = next(s for s in figures["sources"] if s["key"] == "kigis-invoices")
        self.assertEqual(source["reason"], "noch nie gelesen")
        # A read that ended before the week did is just as unavailable.
        self.sync("kigis-invoices", at(12))
        self.assertFalse(weekly_review.compute(self.user, WEEK)["invoices"]["available"])

    def test_overdue_invoices_per_currency_at_the_end_of_the_week(self):
        self.sync("kigis-invoices")
        self.notice(
            "kigis-invoices", "a", at(1), due="2026-12-10", open_amount="100.00", currency="EUR"
        )
        self.notice(
            "kigis-invoices", "b", at(1), due="2026-12-10", open_amount="50.00", currency="CHF"
        )
        self.notice(
            "kigis-invoices", "c", at(1), due="2026-12-20", open_amount="7.00", currency="EUR"
        )
        self.notice(
            "kigis-invoices",
            "paid",
            at(1),
            resolved=at(11),
            due="2026-12-01",
            open_amount="9",
            currency="EUR",
        )
        self.notice(
            "kigis-invoices", "later", at(15), due="2026-12-01", open_amount="9", currency="EUR"
        )
        invoices = weekly_review.compute(self.user, WEEK)["invoices"]
        by = {t["currency"]: t for t in invoices["totals"]}
        self.assertEqual((by["EUR"]["count"], by["EUR"]["overdue_sum"]), (2, "100.00"))
        self.assertEqual(by["CHF"]["overdue_sum"], "50.00")
        self.assertEqual(invoices["overdue"], 2)

    def test_one_issue_behind_several_cases_counts_once(self):
        self.case(at(1), agira_item=42)
        self.case(at(2), agira_item=42)
        self.case(at(3), sentry_issue="JEEVES-1")
        self.case(at(4), sentry_issue="JEEVES-1")
        self.case(at(5))
        support_figures = weekly_review.compute(self.user, WEEK)["support"]
        self.assertEqual(support_figures["open_at_end"], 3)
        self.assertEqual(sorted(r["cases"] for r in support_figures["records"]), [1, 2, 2])

    def test_case_closed_during_the_week_is_not_open_at_its_end(self):
        closed = self.case(at(1))
        with mock.patch("django.utils.timezone.now", return_value=at(10)):
            support.close(closed, by_user=self.user)
        late = self.case(at(2))
        support.close(late, by_user=self.user)  # closed after the week (NOW)
        self.assertEqual(weekly_review.compute(self.user, WEEK)["support"]["open_at_end"], 1)

    def test_recurring_errors_need_sentry_and_split_new_and_carried(self):
        self.notice("sentry", "OLD", at(1))
        self.notice("sentry", "NEW", at(9))
        self.notice("sentry", "GONE", at(1), resolved=at(5))
        self.assertFalse(weekly_review.compute(self.user, WEEK)["errors"]["available"])
        self.sync("sentry")
        errors = weekly_review.compute(self.user, WEEK)["errors"]
        self.assertEqual((errors["open"], errors["new"], errors["carried"]), (2, 1, 1))

    def test_promises_judged_by_their_history_at_the_end_of_the_week(self):
        with mock.patch("django.utils.timezone.now", return_value=at(1)):
            done_later = commitments.create(
                by_user=self.user,
                direction="mine",
                what="A",
                counterparty="X",
                due_on=date(2026, 12, 10),
            )
            commitments.create(by_user=self.user, direction="mine", what="B", counterparty="Y")
        commitments.complete(done_later, by_user=self.user)  # after the week
        CommitmentEvent.objects.filter(commitment=done_later, action="created").update(at=at(1))
        figures = weekly_review.compute(self.user, WEEK)["commitments"]
        self.assertEqual((figures["open_at_end"], figures["overdue"]), (2, 1))


class ReplayTests(Base):
    def test_replaying_a_fixed_week_gives_the_same_totals(self):
        self.sync("kigis-invoices")
        self.sync("sentry")
        self.proposal(at(8), at(8, 14))
        self.notice(
            "kigis-invoices", "a", at(1), due="2026-12-10", open_amount="100.00", currency="EUR"
        )
        self.case(at(2), agira_item=7)
        first = weekly_review.generate(self.user, WEEK, by_user=self.user)
        before = weekly_review.totals(first.figures)
        # Later activity does not change the past week.
        later = timezone.make_aware(datetime(2026, 12, 20, 9))
        with mock.patch("django.utils.timezone.now", return_value=later):
            self.proposal(at(17), at(17, 12))
            self.case(at(18), agira_item=8)
            self.notice(
                "kigis-invoices", "b", at(18), due="2026-12-01", open_amount="5", currency="EUR"
            )
            self.sync("kigis-invoices", later)
            again = weekly_review.generate(self.user, WEEK, by_user=self.user)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(weekly_review.totals(again.figures), before)
        self.assertEqual(WeeklyReview.objects.count(), 1)

    def test_week_that_has_not_ended_is_refused(self):
        with self.assertRaises(weekly_review.ReviewError):
            weekly_review.generate(
                self.user, weekly_review.Week(date(2026, 12, 14), date(2026, 12, 21))
            )

    def test_comparison_with_the_previous_week(self):
        self.proposal(at(1))  # open at the end of both weeks
        self.proposal(at(9))
        report = weekly_review.generate(self.user, WEEK, by_user=self.user)
        row = next(r for r in weekly_review.comparison(report) if r["key"] == "approvals_open")
        self.assertEqual((row["value"], row["previous"], row["delta"]), (2, 1, 1))
        invoices = next(
            r for r in weekly_review.comparison(report) if r["key"] == "invoices_overdue"
        )
        self.assertIsNone(invoices["delta"])

    def test_last_complete_week_follows_the_first_weekday(self):
        self.assertEqual(
            weekly_review.last_complete_week(self.user, today=date(2026, 12, 16)), WEEK
        )
        weekly_review.configure(self.user, week_starts_on=6, scheduled=False, by_user=self.user)
        week = weekly_review.last_complete_week(self.user, today=date(2026, 12, 16))
        self.assertEqual((week.start, week.end), (date(2026, 12, 6), date(2026, 12, 13)))


class GroupTests(Base):
    def test_findings_grouped_by_confirmed_customer(self):
        self.sync("kigis-invoices")
        org = entities.create(
            by_user=self.user, kind="organization", name="Müller GmbH", context="perculasoft"
        )
        EntityIdentifier.objects.create(
            entity=org,
            on_behalf_of=self.user,
            context="perculasoft",
            scheme="kigis:partner",
            value="p1",
        )
        candidate = Entity.objects.create(
            kind="organization", name="Neu AG", context="perculasoft", on_behalf_of=self.user
        )
        EntityIdentifier.objects.create(
            entity=candidate,
            on_behalf_of=self.user,
            context="perculasoft",
            scheme="kigis:partner",
            value="p2",
        )
        self.notice(
            "kigis-invoices",
            "a",
            at(1),
            due="2026-12-10",
            open_amount="1",
            currency="EUR",
            partner_id="p1",
        )
        self.notice(
            "kigis-invoices",
            "b",
            at(1),
            due="2026-12-10",
            open_amount="1",
            currency="EUR",
            partner_id="p2",
        )
        with mock.patch("django.utils.timezone.now", return_value=at(1)):
            commitments.create(
                by_user=self.user, direction="mine", what="Angebot", counterparty="Müller GmbH"
            )
        groups = {g["name"] or "—": g for g in weekly_review.compute(self.user, WEEK)["groups"]}
        self.assertEqual(groups["Müller GmbH"]["invoices"], 1)
        self.assertEqual(groups["Müller GmbH"]["commitments"], 1)
        # A candidate customer is not trusted for grouping.
        self.assertEqual(groups["—"]["invoices"], 1)


class ScheduleTests(Base):
    def test_schedule_only_after_two_reviewed_reports_and_never_sends(self):
        with self.assertRaises(weekly_review.ReviewError):
            weekly_review.configure(self.user, week_starts_on=0, scheduled=True, by_user=self.user)
        for start in (date(2026, 11, 23), date(2026, 11, 30)):
            report = weekly_review.generate(
                self.user, weekly_review.Week(start, start + timedelta(days=7))
            )
            weekly_review.mark_reviewed(report, by_user=self.user)
        weekly_review.configure(self.user, week_starts_on=0, scheduled=True, by_user=self.user)
        with mock.patch("jeeves.connections.tools.call_tool") as call:
            self.assertEqual(weekly_review.run_scheduled(today=date(2026, 12, 16)), 1)
            self.assertEqual(weekly_review.run_scheduled(today=date(2026, 12, 16)), 0)
        call.assert_not_called()
        report = WeeklyReview.objects.get(week_start=WEEK.start)
        self.assertEqual(report.origin, "scheduled")


class ViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_generate_read_and_mark_reviewed(self):
        self.assertContains(self.client.get(reverse("web:weekly_reviews")), "Bericht erzeugen")
        response = self.client.post(reverse("web:weekly_review_new"))
        report = WeeklyReview.objects.get()
        self.assertEqual(report.week_start, WEEK.start)
        self.assertRedirects(response, reverse("web:weekly_review", args=[report.pk]))
        page = self.client.get(reverse("web:weekly_review", args=[report.pk]))
        self.assertContains(page, "nicht verfügbar")
        self.client.post(reverse("web:weekly_review_mark", args=[report.pk]))
        report.refresh_from_db()
        self.assertIsNotNone(report.reviewed_at)

    def test_other_users_report_is_not_found(self):
        other = get_user_model().objects.create_user("x", password="pw")
        report = weekly_review.generate(other, WEEK)
        self.assertEqual(
            self.client.get(reverse("web:weekly_review", args=[report.pk])).status_code, 404
        )
