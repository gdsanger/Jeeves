"""The day plan (ADR 0121): free time from calendar snapshots, order of work, pinned blocks."""

from datetime import UTC, date, datetime, time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from jeeves.audit.models import AuditEntry
from jeeves.orchestration import briefing, day_plan
from jeeves.orchestration.day_plan import Candidate, Interval
from jeeves.orchestration.models import (
    CalendarEvent,
    Commitment,
    DayPlanPin,
    DayPlanSettings,
    Todo,
)

MONDAY = date(2027, 1, 4)
DST_DAY = date(2027, 3, 28)  # clocks jump from 02:00 to 03:00 in Europe/Berlin
FRESH = [
    {
        "key": "m365:a|c",
        "label": "Kalender",
        "state": "fresh",
        "warn": False,
        "message": "ok",
        "path": "",
    }
]
STALE = [
    {
        "key": "m365:a|c",
        "label": "Kalender",
        "state": "stale",
        "warn": True,
        "message": "veraltet",
        "path": "",
    }
]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(hour, minute))).astimezone(UTC)


def calendars(rows):
    return mock.patch(
        "jeeves.orchestration.day_plan.dashboard.calendar_freshness", return_value=rows
    )


class FakeTodo:
    def __init__(self, pk, minutes, *, splittable=False, not_before=None):
        self.pk, self.estimate_minutes = pk, minutes
        self.splittable, self.not_before = splittable, not_before


def cand(pk, minutes, **kw):
    return Candidate(FakeTodo(pk, minutes, **kw), (pk,), [])


class FitTests(SimpleTestCase):
    """The pure part: no database."""

    def gaps(self):
        # Two disconnected 45-minute gaps.
        return [
            Interval(at(MONDAY, 9), at(MONDAY, 9, 45)),
            Interval(at(MONDAY, 11), at(MONDAY, 11, 45)),
        ]

    def test_90_minutes_do_not_fit_into_two_45_minute_gaps(self):
        placed, unfit = day_plan.fit([cand(1, 90)], self.gaps())
        self.assertEqual(placed, [])
        self.assertEqual(unfit[0][1], "no_gap")

    def test_splitting_must_be_allowed_explicitly(self):
        placed, unfit = day_plan.fit([cand(1, 90, splittable=True)], self.gaps())
        self.assertEqual(unfit, [])
        self.assertEqual(
            placed[0].blocks,
            [
                Interval(at(MONDAY, 9), at(MONDAY, 9, 45)),
                Interval(at(MONDAY, 11), at(MONDAY, 11, 45)),
            ],
        )

    def test_split_pieces_are_never_shorter_than_the_minimum(self):
        gaps = [
            Interval(at(MONDAY, 9), at(MONDAY, 9, 20)),
            Interval(at(MONDAY, 10), at(MONDAY, 11)),
        ]
        placed, unfit = day_plan.fit([cand(1, 70, splittable=True)], gaps)
        self.assertEqual(placed, [])
        self.assertEqual(unfit[0][1], "no_time")

    def test_order_and_buffer_between_todos(self):
        gaps = [Interval(at(MONDAY, 9), at(MONDAY, 12))]
        placed, _unfit = day_plan.fit(
            [cand(1, 60), cand(2, 60)], gaps, buffer=timedelta(minutes=10)
        )
        self.assertEqual(placed[0].blocks[0], Interval(at(MONDAY, 9), at(MONDAY, 10)))
        self.assertEqual(placed[1].blocks[0], Interval(at(MONDAY, 10, 10), at(MONDAY, 11, 10)))

    def test_focus_time_is_filled_first(self):
        gaps = [Interval(at(MONDAY, 9), at(MONDAY, 17))]
        focus = [Interval(at(MONDAY, 14), at(MONDAY, 16))]
        placed, _ = day_plan.fit([cand(1, 60)], gaps, focus=focus)
        self.assertEqual(placed[0].blocks[0].start, at(MONDAY, 14))
        self.assertTrue(placed[0].focus)

    def test_earliest_start_is_respected(self):
        gaps = [Interval(at(MONDAY, 9), at(MONDAY, 17))]
        placed, _ = day_plan.fit([cand(1, 30, not_before=at(MONDAY, 13))], gaps)
        self.assertEqual(placed[0].blocks[0].start, at(MONDAY, 13))

    def test_overloaded_day_lists_what_does_not_fit(self):
        gaps = [Interval(at(MONDAY, 9), at(MONDAY, 10))]
        placed, unfit = day_plan.fit([cand(1, 45), cand(2, 45), cand(3, 30)], gaps)
        self.assertEqual([p.candidate.todo.pk for p in placed], [1])
        self.assertEqual([(c.todo.pk, r) for c, r in unfit], [(2, "no_time"), (3, "no_time")])

    def test_merge_overlapping_intervals(self):
        merged = day_plan.merge(
            [
                Interval(at(MONDAY, 10), at(MONDAY, 11)),
                Interval(at(MONDAY, 9), at(MONDAY, 10, 30)),
                Interval(at(MONDAY, 13), at(MONDAY, 14)),
            ]
        )
        self.assertEqual(
            merged,
            [
                Interval(at(MONDAY, 9), at(MONDAY, 11)),
                Interval(at(MONDAY, 13), at(MONDAY, 14)),
            ],
        )

    def test_focus_periods_are_parsed_strictly(self):
        self.assertEqual(day_plan.parse_periods("09:00-11:00, 14:00-15:30")[1][1], time(15, 30))
        for wrong in ("9-11", "11:00-09:00", "morgens"):
            with self.assertRaises(ValueError):
                day_plan.parse_periods(wrong)


class PlanTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        DayPlanSettings.objects.create(
            on_behalf_of=self.user, work_start=time(9), work_end=time(17), buffer_minutes=0
        )

    def todo(self, title, minutes=None, **kw):
        return Todo.objects.create(
            on_behalf_of=self.user, text=title, title=title, estimate_minutes=minutes, **kw
        )

    def event(self, start, end, *, calendar="a@x", show_as="busy", all_day=False):
        return CalendarEvent.objects.create(
            source="m365:a",
            calendar=calendar,
            external_id=f"{calendar}-{start.isoformat()}",
            title="Termin",
            starts_at=start,
            ends_at=end,
            all_day=all_day,
            show_as=show_as,
            on_behalf_of=self.user,
            last_seen_at=timezone.now(),
        )

    def build(self, day=MONDAY, rows=FRESH):
        with calendars(rows):
            return day_plan.build(self.user, day)

    def test_overlapping_meetings_across_calendars_are_merged(self):
        self.event(at(MONDAY, 9), at(MONDAY, 11), calendar="a@x")
        self.event(at(MONDAY, 10), at(MONDAY, 12), calendar="b@x")
        self.event(at(MONDAY, 12), at(MONDAY, 16, 30), show_as="free")  # leaves time free
        self.event(at(MONDAY, 13), at(MONDAY, 16, 30), show_as="tentative")
        task = self.todo("Angebot", 60)
        plan = self.build()
        self.assertEqual(plan.free_minutes, 60 + 30)
        self.assertEqual(plan.placed[0].candidate.todo, task)
        self.assertEqual(plan.placed[0].blocks[0], Interval(at(MONDAY, 12), at(MONDAY, 13)))

    def test_all_day_events_block_only_when_busy(self):
        self.event(at(MONDAY, 0), at(MONDAY + timedelta(days=1), 0), show_as="free", all_day=True)
        self.todo("Bericht", 60)
        self.assertEqual(self.build().free_minutes, 8 * 60)
        self.event(
            at(MONDAY, 0),
            at(MONDAY + timedelta(days=1), 0),
            calendar="b@x",
            show_as="oof",
            all_day=True,
        )
        plan = self.build()
        self.assertEqual(plan.free_minutes, 0)
        self.assertEqual(plan.placed, [])
        self.assertTrue(plan.overloaded)

    def test_daylight_saving_day_has_its_real_length(self):
        DayPlanSettings.objects.filter(on_behalf_of=self.user).update(
            work_start=time(0), work_end=time(6), workdays="1234567"
        )
        self.todo("Fünfeinhalb Stunden", 330)
        plan = self.build(DST_DAY)
        self.assertEqual(plan.free_minutes, 5 * 60)  # 00:00-06:00 local is five real hours
        self.assertEqual(plan.unfit[0][1], "no_time")
        Todo.objects.update(estimate_minutes=300)
        plan = self.build(DST_DAY)
        block = plan.placed[0].blocks[0]
        self.assertEqual(timezone.localtime(block.end).hour, 6)

    def test_blocked_and_unestimated_todos_are_listed_not_planned(self):
        self.todo("Wartet", 30, blocked_by="Antwort von Kalle")
        self.todo("Ohne Dauer")
        plan = self.build()
        self.assertEqual(plan.placed, [])
        self.assertEqual([c.todo.title for c in plan.blocked], ["Wartet"])
        self.assertEqual([c.todo.title for c in plan.unestimated], ["Ohne Dauer"])
        # A blocked todo is never a priority; one without estimate is not planned either.
        self.assertEqual(plan.priorities, [])

    def test_stale_availability_shows_priorities_without_times(self):
        self.todo("Wichtig", 60, priority=1)
        plan = self.build(rows=STALE)
        self.assertTrue(plan.stale)
        self.assertEqual(plan.placed, [])
        self.assertEqual(plan.priorities[0]["candidate"].todo.title, "Wichtig")
        self.assertEqual(plan.priorities[0]["blocks"], [])
        self.assertTrue(self.build(rows=[]).no_calendar)

    def test_promises_first_then_deadline_then_priority(self):
        self.todo("Hoch", 30, priority=1)
        self.todo("Fällig", 30, due_on=MONDAY)
        promised = self.todo("Zugesagt", 30, priority=4)
        Commitment.objects.create(
            on_behalf_of=self.user,
            direction=Commitment.Direction.MINE,
            what="Angebot",
            counterparty="Kalle",
            todo=promised,
        )
        plan = self.build()
        self.assertEqual(
            [p["candidate"].todo.title for p in plan.priorities], ["Zugesagt", "Fällig", "Hoch"]
        )
        self.assertIn("Zusage an Kalle", plan.priorities[0]["candidate"].reasons)

    def test_pinned_block_survives_recalculation(self):
        first = self.todo("Erste", 60, priority=1)
        second = self.todo("Zweite", 60, priority=4)
        day_plan.pin(self.user, second, MONDAY, time(9), time(10))
        self.event(at(MONDAY, 10), at(MONDAY, 11))
        plan = self.build()
        self.assertEqual(plan.priorities[0]["candidate"].todo, second)
        self.assertTrue(plan.priorities[0]["placed"].pinned)
        self.assertEqual(plan.priorities[0]["blocks"][0].start, at(MONDAY, 9))
        others = [p for p in plan.placed if not p.pinned]
        self.assertEqual(others[0].candidate.todo, first)
        self.assertEqual(others[0].blocks[0].start, at(MONDAY, 11))
        # A meeting that lands on the pin later is flagged, the pin stays.
        self.event(at(MONDAY, 9, 30), at(MONDAY, 9, 45), calendar="b@x")
        plan = self.build()
        self.assertTrue(plan.priorities[0]["placed"].conflict)
        self.assertEqual(DayPlanPin.objects.count(), 1)
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.day_plan_pinned").exists())

    def test_today_plans_only_from_now(self):
        self.todo("Jetzt", 30)
        today = timezone.localdate()
        DayPlanSettings.objects.filter(on_behalf_of=self.user).update(
            work_start=time(0), work_end=time(23, 59), workdays="1234567"
        )
        with calendars(FRESH):
            plan = day_plan.build(self.user, today, now=at(today, 12, 2))
        self.assertEqual(plan.placed[0].blocks[0].start, at(today, 12, 5))

    def test_follow_up_later_and_not_before_next_day_wait(self):
        self.todo("Später", 30, follow_up_on=MONDAY + timedelta(days=2))
        self.todo("Morgen", 30, not_before=at(MONDAY + timedelta(days=1), 8))
        plan = self.build()
        self.assertEqual(plan.later, 2)
        self.assertEqual(plan.placed, [])

    def test_calendars_are_never_called(self):
        self.todo("Lesen", 30)
        with mock.patch("jeeves.orchestration.calendar.read") as read:
            self.build()
        read.assert_not_called()

    def test_briefing_lists_priorities(self):
        self.todo("Konzept", 60, priority=1)
        with calendars(STALE):
            rows = day_plan.briefing_rows(self.user, MONDAY)
        self.assertEqual(rows[0]["title"], "Konzept")
        self.assertEqual(rows[0]["time"], "")
        with calendars(STALE):
            content = briefing.compose(self.user, today=MONDAY)
        self.assertEqual(content["priorities"], rows)
        text = briefing.text(content)
        self.assertIn("Vorschlag für heute", text)


class DefaultSettingsTests(TestCase):
    """Regression: without a saved settings row the plan of a working day with a fresh
    calendar crashed (``"09:00"`` instead of a ``time``), and with it the home page."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")

    def test_unsaved_settings_carry_times(self):
        config = day_plan.settings_for(self.user)
        self.assertIsNone(config.pk)
        self.assertEqual((config.work_start, config.work_end), (time(9), time(17)))

    def test_working_day_with_fresh_calendar_plans_without_settings(self):
        Todo.objects.create(
            on_behalf_of=self.user, text="Bericht", title="Bericht", estimate_minutes=60
        )
        with calendars(FRESH):
            plan = day_plan.build(self.user, MONDAY, now=at(MONDAY, 7))
        self.assertTrue(plan.working)
        self.assertEqual(plan.placed[0].blocks[0].start, at(MONDAY, 9))

    def test_home_and_day_plan_answer_on_a_working_day_without_settings(self):
        with (
            calendars(FRESH),
            mock.patch("django.utils.timezone.now", return_value=at(MONDAY, 7)),
        ):
            self.client.force_login(self.user)  # the session lives in the patched time
            for name in ("web:home", "web:day_plan", "web:day_plan_card"):
                with self.subTest(name):
                    self.assertEqual(self.client.get(reverse(name)).status_code, 200)


class ViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="pw")
        self.client.force_login(self.user)
        self.todo = Todo.objects.create(
            on_behalf_of=self.user, text="Bericht", title="Bericht", estimate_minutes=60
        )

    def test_page_and_card(self):
        with calendars(STALE):
            page = self.client.get(reverse("web:day_plan"))
            card = self.client.get(reverse("web:day_plan_card"))
        self.assertContains(page, "Bericht")
        self.assertContains(page, "ohne genaue Zeiten")
        self.assertContains(card, "Heute planen")

    def test_pin_and_unpin(self):
        url = reverse("web:day_plan_pin", args=[self.todo.pk])
        response = self.client.post(url, {"day": "2027-01-04", "start": "10:00", "end": "11:00"})
        self.assertEqual(response.status_code, 302)
        pin = DayPlanPin.objects.get()
        self.assertEqual(timezone.localtime(pin.starts_at).hour, 10)
        self.client.post(reverse("web:day_plan_unpin", args=[self.todo.pk]), {"day": "2027-01-04"})
        self.assertFalse(DayPlanPin.objects.exists())

    def test_foreign_todo_cannot_be_pinned(self):
        other = get_user_model().objects.create_user("fremd")
        theirs = Todo.objects.create(on_behalf_of=other, text="x", title="x")
        url = reverse("web:day_plan_pin", args=[theirs.pk])
        response = self.client.post(url, {"day": "2027-01-04", "start": "10:00", "end": "11:00"})
        self.assertEqual(response.status_code, 404)

    def test_settings_are_validated(self):
        url = reverse("web:day_plan_settings")
        data = {
            "work_start": "08:00",
            "work_end": "16:00",
            "workdays": "12345",
            "buffer_minutes": 5,
            "focus_periods": "8-10",
            "min_chunk_minutes": 30,
        }
        with calendars(FRESH):
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 400)
        data["focus_periods"] = "08:00-10:00"
        self.client.post(url, data)
        self.assertEqual(DayPlanSettings.objects.get().work_start, time(8))

    def test_todo_form_edits_planning_fields(self):
        response = self.client.post(
            reverse("web:todo", args=[self.todo.pk]),
            {
                "title": "Bericht",
                "priority": 3,
                "estimate_minutes": 90,
                "blocked_by": "Zahlen von KiGis",
                "splittable": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.estimate_minutes, 90)
        self.assertTrue(self.todo.splittable)
        self.assertEqual(self.todo.blocked_by, "Zahlen von KiGis")
