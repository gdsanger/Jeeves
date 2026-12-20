"""Budget reservations (ADR 0114).

Prices in these tests: input is free, output costs EUR 1000 per million tokens, so a call with
``max_tokens=800`` has an upper bound of exactly EUR 0.80. The fake provider answers with 500
output tokens, so a finished call costs EUR 0.50.
"""

import datetime
import threading
import time
from decimal import Decimal
from unittest import mock

from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from jeeves.ai import budget, gateway
from jeeves.ai.gateway import BudgetExceeded, GatewayError, Message, ModelChoice
from jeeves.ai.models import AiCall, BudgetAlert, BudgetReservation, ModelPrice
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.base import Attachment, CompletionRequest, ProviderError, Usage
from jeeves.ai.providers.fake import FakeProvider

CHOICE = ModelChoice("fake", "fake-model")
STRICT = {
    "JEEVES_AI_BUDGET_MODE": "strict",
    "JEEVES_AI_MAX_RETRIES": 0,
    "JEEVES_AI_MONTHLY_BUDGET_EUR": "1",
    "JEEVES_USD_EUR_RATE": "1",
}
State = BudgetReservation.State


def price(model="fake-model", provider="fake", **kw):
    defaults = {"input_per_mtok": Decimal("0"), "output_per_mtok": Decimal("1000")}
    defaults.update(kw)
    return ModelPrice.objects.create(
        provider=provider,
        model=model,
        valid_from=datetime.date(2026, 1, 1),
        currency="EUR",
        **defaults,
    )


def ask(max_tokens=800):
    return gateway.complete(
        CHOICE, system="", messages=[Message("user", "x")], max_tokens=max_tokens
    )


def hold(bound="0.8", *, run_urn=None, priority="interactive"):
    return budget.reserve(
        choice=CHOICE,
        kind="complete",
        skill="",
        run_urn=run_urn,
        bound=Decimal(bound),
        estimate=Decimal(bound) / 2,
        priority=priority,
    )


class SlowProvider(FakeProvider):
    def complete(self, request):
        time.sleep(0.3)
        return super().complete(request)


class DyingProvider(FakeProvider):
    def complete(self, request):
        raise SystemExit("worker timeout")


@override_settings(**STRICT)
class StrictModeTests(TestCase):
    def setUp(self):
        price()

    def test_a_call_reserves_before_the_provider_and_settles_once(self):
        with override_provider("fake", FakeProvider()):
            ask()
        reservation = BudgetReservation.objects.get()
        self.assertEqual(reservation.state, State.SETTLED)
        self.assertEqual(reservation.reserved_eur, Decimal("0.8"))
        self.assertEqual(reservation.actual_eur, Decimal("0.5"))
        call = AiCall.objects.get()
        self.assertEqual(call.reservation, reservation)
        self.assertEqual(call.cost_eur, Decimal("0.5"))
        # Settled money is booked, no longer held: nothing is counted twice.
        self.assertEqual(budget.reserved_total(), 0)
        self.assertEqual(budget.booked_month(), Decimal("0.5"))

    @override_settings(JEEVES_AI_BUDGET_MODE="observe")
    def test_observation_mode_keeps_the_booked_month_guard_and_writes_no_reservation(self):
        with override_provider("fake", FakeProvider()):
            ask(max_tokens=5000)  # upper bound EUR 5 against a budget of 1: still allowed
        self.assertEqual(BudgetReservation.objects.count(), 0)
        self.assertEqual(AiCall.objects.get().status, AiCall.Status.OK)
        AiCall.objects.create(
            provider="fake",
            model="fake-model",
            requested_model="fake-model",
            kind="complete",
            status="ok",
            cost_eur=Decimal("1"),
        )
        with override_provider("fake", FakeProvider()) as fake, self.assertRaises(BudgetExceeded):
            ask(max_tokens=1)
        self.assertEqual(fake.requests, [])

    def test_a_call_whose_upper_bound_does_not_fit_is_refused_before_the_provider(self):
        with (
            override_provider("fake", FakeProvider()) as fake,
            self.assertRaises(BudgetExceeded) as caught,
        ):
            ask(max_tokens=1500)
        self.assertEqual(caught.exception.error_type, "budget_exceeded")
        self.assertEqual(fake.requests, [])
        self.assertEqual(AiCall.objects.get().status, AiCall.Status.BUDGET_EXCEEDED)
        self.assertEqual(BudgetReservation.objects.count(), 0)

    def test_a_held_reservation_counts_against_the_next_call(self):
        held = hold("0.8")
        with override_provider("fake", FakeProvider()) as fake, self.assertRaises(BudgetExceeded):
            ask(max_tokens=300)
        self.assertEqual(fake.requests, [])
        budget.release(held, lambda row: [])
        with override_provider("fake", FakeProvider()):
            ask(max_tokens=300)

    def test_what_cannot_be_bounded_is_refused(self):
        with self.assertRaises(BudgetExceeded) as caught:
            gateway.begin_agent_session(CHOICE, skill="research")  # no cap
        self.assertEqual(caught.exception.error_type, "unknown_bound")
        call = AiCall.objects.get()
        self.assertEqual((call.status, call.error_type), ("budget_exceeded", "unknown_bound"))

    def test_a_timeout_keeps_the_upper_bound_counted(self):
        failing = FakeProvider(error=ProviderError("late", error_type="connection"))
        with override_provider("fake", failing), self.assertRaises(GatewayError):
            ask()
        reservation = BudgetReservation.objects.get()
        self.assertEqual(reservation.state, State.UNCERTAIN)
        self.assertEqual(budget.reserved_total(), Decimal("0.8"))
        call = AiCall.objects.get()
        self.assertEqual((call.status, call.cost_eur), ("error", 0))
        with override_provider("fake", FakeProvider()), self.assertRaises(BudgetExceeded):
            ask(max_tokens=300)

    def test_a_request_the_provider_rejected_frees_the_reservation(self):
        failing = FakeProvider(error=ProviderError("bad", error_type="http_400"))
        with override_provider("fake", failing), self.assertRaises(GatewayError):
            ask()
        self.assertEqual(BudgetReservation.objects.get().state, State.RELEASED)
        self.assertEqual(budget.reserved_total(), 0)

    def test_a_dying_worker_leaves_the_reservation_uncertain(self):
        with override_provider("fake", DyingProvider()), self.assertRaises(SystemExit):
            ask()
        reservation = BudgetReservation.objects.get()
        self.assertEqual(
            (reservation.state, reservation.error_type), (State.UNCERTAIN, "interrupted")
        )
        self.assertEqual(budget.reserved_total(), Decimal("0.8"))

    def test_a_crashed_worker_shows_up_as_uncertain_and_stays_counted(self):
        hold("0.8")
        BudgetReservation.objects.update(created_at=timezone.now() - datetime.timedelta(hours=2))
        self.assertEqual(len(budget.overview()["uncertain_rows"]), 1)  # judged at display time
        self.assertEqual(budget.sweep_stale(), 1)
        reservation = BudgetReservation.objects.get()
        self.assertEqual(
            (reservation.state, reservation.error_type), (State.UNCERTAIN, "worker_lost")
        )
        self.assertEqual(budget.reserved_total(), Decimal("0.8"))

    def test_a_call_belongs_to_the_period_it_started_in(self):
        start = datetime.datetime(2026, 1, 31, 22, 30, tzinfo=datetime.UTC)  # 23:30 Berlin
        with mock.patch("django.utils.timezone.now", return_value=start):
            reservation = hold("0.5")
        self.assertEqual(reservation.period_month, datetime.date(2026, 1, 1))
        call = gateway._settle(
            CHOICE,
            "complete",
            ModelPrice.objects.get(provider="fake"),
            skill="",
            run_urn=None,
            started=time.monotonic(),
            served_model="",
            usage=Usage(output_tokens=300),
            status="ok",
            reservation=reservation,
        )  # settles after the month changed
        self.assertEqual(call.period_month, datetime.date(2026, 1, 1))
        self.assertEqual(call.period_day, datetime.date(2026, 1, 31))
        self.assertEqual(budget.booked_month(datetime.date(2026, 1, 1)), Decimal("0.3"))
        self.assertEqual(budget.booked_day(datetime.date(2026, 1, 31)), Decimal("0.3"))
        self.assertEqual(budget.booked_month(datetime.date(2026, 2, 1)), 0)
        self.assertEqual(budget.reserved_total(month=datetime.date(2026, 1, 1)), 0)

    def test_a_session_with_several_models_settles_one_reservation_once(self):
        price(model="helper-model")
        ticket = gateway.begin_agent_session(CHOICE, skill="research", cap_eur=Decimal("0.9"))
        usage = {"fake-model": Usage(output_tokens=100), "helper-model": Usage(output_tokens=200)}
        first = gateway.settle_agent_session(ticket, usage, ok=True)
        again = gateway.settle_agent_session(ticket, usage, ok=True)  # duplicate settlement
        self.assertEqual(len(first), 2)
        self.assertEqual([c.pk for c in again], [c.pk for c in first])
        self.assertEqual(AiCall.objects.count(), 2)
        reservation = BudgetReservation.objects.get()
        self.assertEqual(
            (reservation.state, reservation.actual_eur), (State.SETTLED, Decimal("0.3"))
        )

    def test_an_agent_timeout_stays_uncertain_until_a_person_reconciles_it(self):
        ticket = gateway.begin_agent_session(CHOICE, skill="research", cap_eur=Decimal("0.9"))
        gateway.settle_agent_session(
            ticket, {}, ok=False, error_type="timeout", fallback_cost_eur=Decimal("0.9")
        )
        reservation = BudgetReservation.objects.get()
        self.assertEqual(reservation.state, State.UNCERTAIN)
        self.assertEqual(budget.reserved_total(), Decimal("0.9"))
        self.assertEqual(budget.booked_month(), 0)
        gateway.reconcile_reservation(reservation.pk, Decimal("0.3"))
        gateway.reconcile_reservation(reservation.pk, Decimal("0.3"))  # done once only
        reservation.refresh_from_db()
        self.assertEqual(
            (reservation.state, reservation.actual_eur), (State.RECONCILED, Decimal("0.3"))
        )
        self.assertEqual(AiCall.objects.filter(error_type="reconciled").count(), 1)
        self.assertEqual(budget.reserved_total(), 0)
        self.assertEqual(budget.booked_month(), Decimal("0.3"))

    def test_a_session_that_never_started_frees_its_reservation(self):
        ticket = gateway.begin_agent_session(CHOICE, skill="research", cap_eur=Decimal("0.9"))
        gateway.settle_agent_session(ticket, {}, ok=False, error_type="clone_failed")
        self.assertEqual(BudgetReservation.objects.get().state, State.RELEASED)
        self.assertEqual(budget.reserved_total(), 0)

    def test_a_search_reserves_its_price_and_settles_once(self):
        price(model="web-search", output_per_mtok=0, per_request=Decimal("0.5"))
        choice = ModelChoice("fake", "web-search")
        ticket = gateway.begin_service_call(choice, skill="web_search")
        self.assertEqual(ticket.reservation.reserved_eur, Decimal("0.5"))
        gateway.settle_service_call(choice, ticket, skill="web_search")
        gateway.settle_service_call(choice, ticket, skill="web_search")
        self.assertEqual(AiCall.objects.get().cost_eur, Decimal("0.5"))
        self.assertEqual(BudgetReservation.objects.get().state, State.SETTLED)

    def test_a_deficit_session_cap_does_not_leave_budget_for_the_cap(self):
        ticket = gateway.begin_agent_session(CHOICE, skill="research", cap_eur=Decimal("0.6"))
        self.assertEqual(gateway.budget_left_eur(ticket), Decimal("1"))  # own hold excluded
        self.assertEqual(gateway.budget_left_eur(), Decimal("0.4"))


@override_settings(**STRICT)
class UpperBoundTests(TestCase):
    def request(self, **kw):
        defaults = {"model": "x", "system": "", "messages": [Message("user", "")], "max_tokens": 0}
        defaults.update(kw)
        return CompletionRequest(**defaults)

    def test_the_dearest_fallback_model_sets_the_bound(self):
        ModelPrice.objects.filter(provider="anthropic").delete()
        prices = {
            m: price(model=m, provider="anthropic", output_per_mtok=Decimal(o))
            for m, o in [("claude-opus-5-5", 5), ("claude-sonnet-5-5", 2), ("claude-fable-5-2", 30)]
        }
        choice = ModelChoice("anthropic", "claude-sonnet-5-5")
        quote = gateway._model_quote(self.request(max_tokens=1_000_000))
        bound, estimate = quote(choice, prices["claude-sonnet-5-5"])
        self.assertEqual(bound, Decimal("30"))
        self.assertEqual(estimate, Decimal("1"))  # expected: the requested model, half the output
        prices["claude-fable-5-2"].delete()
        self.assertIsNone(quote(choice, prices["claude-sonnet-5-5"]))  # unknown: refused

    @override_settings(
        JEEVES_AI_MAX_RETRIES=2, JEEVES_AI_IMAGE_TOKENS=5000, JEEVES_AI_PDF_TOKENS_MAX=100
    )
    def test_attachments_and_retries_widen_the_bound(self):
        cheap = price(input_per_mtok=Decimal("1000"), output_per_mtok=Decimal("0"))
        image = Message("user", "", (Attachment("image/png", b"x"),))
        bound, _ = gateway._model_quote(self.request(messages=[image]))(CHOICE, cheap)
        self.assertEqual(bound, Decimal("15"))  # 5000 tokens x 1000/M, three attempts
        pdf = Message("user", "", (Attachment("application/pdf", b"x" * 1000),))
        bound, _ = gateway._model_quote(self.request(messages=[pdf]))(CHOICE, cheap)
        self.assertEqual(bound, Decimal("0.3"))  # capped at 100 tokens, three attempts

    def test_the_dearest_input_rate_counts(self):
        dear_write = price(
            input_per_mtok=Decimal("1"),
            cache_write_per_mtok=Decimal("1000"),
            output_per_mtok=Decimal("0"),
        )
        msg = Message("user", "x" * 1000)
        bound, _ = gateway._model_quote(self.request(messages=[msg]))(CHOICE, dear_write)
        self.assertEqual(bound, Decimal("1"))  # 1000 bytes x 1000/M


@override_settings(**STRICT)
class VerifiedCapTests(TestCase):
    """A token heuristic alone cannot bound what a paid provider bills: strict mode needs a
    verified ceiling per provider/model/kind for Anthropic (ADR 0114)."""

    MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2")

    def setUp(self):
        for model in self.MODELS:
            price(model=model, provider="anthropic", output_per_mtok=Decimal("1"))
        self.choice = ModelChoice("anthropic", "claude-sonnet-5-5")

    def ask(self):
        return gateway.complete(
            self.choice, system="", messages=[Message("user", "x")], max_tokens=100
        )

    def test_a_paid_model_without_a_verified_cap_is_refused_before_the_provider(self):
        with (
            override_provider("anthropic", FakeProvider("anthropic")) as fake,
            self.assertRaises(BudgetExceeded) as caught,
        ):
            self.ask()
        self.assertEqual(caught.exception.error_type, "unknown_bound")
        self.assertEqual(fake.requests, [])
        self.assertEqual(BudgetReservation.objects.count(), 0)

    @override_settings(JEEVES_AI_VERIFIED_CAPS_EUR={"anthropic/claude-sonnet-5-5/complete": "0.9"})
    def test_the_verified_cap_is_what_is_reserved_when_it_is_higher(self):
        with override_provider("anthropic", FakeProvider("anthropic")):
            self.ask()
        self.assertEqual(BudgetReservation.objects.get().reserved_eur, Decimal("0.9"))

    @override_settings(JEEVES_AI_VERIFIED_CAPS_EUR={"anthropic/claude-sonnet-5-5/complete": "1.5"})
    def test_a_cap_larger_than_the_rest_of_the_budget_refuses_the_call(self):
        with (
            override_provider("anthropic", FakeProvider("anthropic")) as fake,
            self.assertRaises(BudgetExceeded),
        ):
            self.ask()
        self.assertEqual(fake.requests, [])

    @override_settings(JEEVES_AI_VERIFIED_CAPS_EUR={"anthropic/claude-sonnet-5-5/complete": "0.9"})
    def test_an_unpriced_fallback_model_makes_the_bound_unknown(self):
        ModelPrice.objects.filter(model="claude-fable-5-2").delete()
        with (
            override_provider("anthropic", FakeProvider("anthropic")) as fake,
            self.assertRaises(BudgetExceeded) as caught,
        ):
            self.ask()
        self.assertEqual(caught.exception.error_type, "unknown_bound")
        self.assertEqual(fake.requests, [])


@override_settings(**STRICT)
class LimitTests(TestCase):
    @override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="100", JEEVES_AI_DAILY_BUDGET_EUR="1")
    def test_daily_limit(self):
        hold("0.8")
        with self.assertRaises(budget.Refusal) as caught:
            hold("0.8")
        self.assertEqual(caught.exception.error_type, "daily_budget_exceeded")

    @override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="100", JEEVES_AI_JOB_LIMIT_EUR="1")
    def test_limit_per_job(self):
        hold("0.8", run_urn="jeeves:task:1")
        hold("0.8", run_urn="jeeves:task:2")  # another job has its own allowance
        with self.assertRaises(budget.Refusal) as caught:
            hold("0.8", run_urn="jeeves:task:1")
        self.assertEqual(caught.exception.error_type, "job_limit_exceeded")
        with self.assertRaises(budget.Refusal):
            hold("1.5")  # a single call above the limit

    @override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="2", JEEVES_AI_BACKGROUND_SHARE_PERCENT=50)
    def test_background_work_has_a_share_interactive_work_keeps_the_rest(self):
        hold("0.8", priority="background")
        with self.assertRaises(budget.Refusal) as caught:
            hold("0.8", priority="background")
        self.assertEqual(caught.exception.error_type, "background_share_exceeded")
        hold("0.8", priority="interactive")

    def test_background_context_marks_the_reservation(self):
        price()
        with gateway.background(), override_provider("fake", FakeProvider()):
            ask()
        self.assertEqual(BudgetReservation.objects.get().priority, "background")


@override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="10")
class AlertTests(TestCase):
    def spend(self, amount):
        gateway._book(CHOICE, "complete", "ok", skill="", run_urn=None, cost=Decimal(amount))

    def test_one_alert_per_month_and_threshold(self):
        self.spend("7")
        self.assertEqual(BudgetAlert.objects.count(), 0)
        self.spend("1")  # 8.0: 75 %
        self.spend("1.5")  # 9.5: 90 %
        self.spend("0.1")  # nothing new
        self.spend("1")  # 10.6: 100 %
        self.spend("1")
        self.assertEqual(
            list(BudgetAlert.objects.order_by("threshold").values_list("threshold", flat=True)),
            [75, 90, 100],
        )
        self.assertEqual(budget.check_alerts(), [])


@override_settings(**STRICT)
class ConcurrentReservationTests(TransactionTestCase):
    """Two workers, EUR 0.80 each, EUR 1 left: only one may go on. Real threads, real commits.

    Only the ``ai`` tables are flushed: the audit table refuses TRUNCATE (CLAUDE.md), and no
    other app references them."""

    available_apps = ["jeeves.ai"]

    def race(self, work):
        outcomes, barrier = [], threading.Barrier(2)

        def run():
            try:
                barrier.wait(timeout=10)
                outcomes.append(work())
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(len(outcomes), 2)
        return outcomes

    def test_two_reservations_of_eighty_cent_against_one_euro_only_one_wins(self):
        def attempt():
            try:
                hold("0.8")
                return "reserved"
            except budget.Refusal as refusal:
                return refusal.error_type

        self.assertEqual(sorted(self.race(attempt)), ["budget_exceeded", "reserved"])
        self.assertEqual(BudgetReservation.objects.count(), 1)

    def test_two_parallel_calls_through_the_gateway_only_one_reaches_the_provider(self):
        price()

        def attempt():
            try:
                ask()
                return "ok"
            except BudgetExceeded as exc:
                return exc.error_type

        with override_provider("fake", SlowProvider()) as provider:
            outcomes = self.race(attempt)
        self.assertEqual(sorted(outcomes), ["budget_exceeded", "ok"])
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(AiCall.objects.filter(status="ok").count(), 1)
        self.assertEqual(AiCall.objects.filter(status="budget_exceeded").count(), 1)
        self.assertEqual(budget.reserved_total(), 0)
        self.assertEqual(budget.booked_month(), Decimal("0.5"))
