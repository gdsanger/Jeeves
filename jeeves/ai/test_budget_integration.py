"""Cross-cutting J04 checks for task ownership, observation and provider boundaries."""

from decimal import Decimal

from django.test import TestCase, override_settings

from jeeves.ai import budget, gateway
from jeeves.ai.models import AiCall, BudgetReservation
from jeeves.ai.providers import override_provider
from jeeves.ai.providers.fake import FakeProvider
from jeeves.ai.tests import CHOICE, HELLO, price


@override_settings(JEEVES_AI_MONTHLY_BUDGET_EUR="10", JEEVES_AI_BUDGET_MODE="strict")
class BudgetIntegrationTests(TestCase):
    @override_settings(JEEVES_AI_BUDGET_MODE="observe")
    def test_comparison_before_enforcement(self):
        price()
        with override_provider("fake", FakeProvider()):
            gateway.complete(CHOICE, system="", messages=HELLO)
        overview = budget.overview()
        self.assertEqual(overview["closed_count"], 1)
        self.assertGreater(overview["estimate"], 0)
        self.assertEqual(overview["actual"], Decimal("0.007"))
        self.assertFalse(BudgetReservation.objects.exists())

    @override_settings(JEEVES_AI_JOB_LIMIT_EUR="1")
    def test_agent_and_child_skill_share_a_task_budget(self):
        price(per_request=Decimal("0.60"))
        with budget.job_scope("jeeves:task:1", background=True):
            ticket = gateway.begin_service_call(CHOICE, run_urn="jeeves:agent:1")
            gateway.settle_service_call(CHOICE, ticket, run_urn="jeeves:agent:1")
        with budget.job_scope("jeeves:task:1", background=True):
            with self.assertRaises(gateway.BudgetExceeded) as caught:
                gateway.begin_service_call(CHOICE, run_urn="jeeves:skill:2")
        self.assertEqual(caught.exception.error_type, "job_limit_exceeded")
        self.assertEqual(ticket.reservation.priority, "background")
        with budget.job_scope("jeeves:task:2", background=False):
            next_ticket = gateway.begin_service_call(CHOICE)
        self.assertEqual(next_ticket.reservation.priority, "interactive")

    def test_timeout_on_a_paid_search_does_not_free_money_or_log_twice(self):
        price(per_request=Decimal("0.80"))
        ticket = gateway.begin_service_call(CHOICE)
        for _ in range(2):
            gateway.settle_service_call(CHOICE, ticket, ok=False, error_type="timeout")
        self.assertEqual(AiCall.objects.count(), 1)
        self.assertEqual(budget.overview()["uncertain"], Decimal("0.80"))
        self.assertEqual(gateway.budget_left_eur(), Decimal("9.20"))

    @override_settings(JEEVES_AI_VERIFIED_CAPS_EUR={})
    def test_paid_provider_requires_an_independent_ceiling(self):
        row = price()
        row.provider = "anthropic"
        row.save()
        choice = gateway.ModelChoice(row.provider, row.model)
        with override_provider("anthropic", FakeProvider()) as provider:
            with self.assertRaises(gateway.BudgetExceeded) as caught:
                gateway.complete(choice, system="", messages=HELLO)
        self.assertEqual(caught.exception.error_type, "unknown_bound")
        self.assertEqual(provider.requests, [])
