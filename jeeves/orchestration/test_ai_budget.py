"""Operator review of unresolved charges (ADR 0114)."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jeeves.ai import budget
from jeeves.ai.models import AiCall
from jeeves.ai.test_budget import State, hold, price
from jeeves.audit.models import AuditEntry
from jeeves.orchestration import ai_budget


class ReconcileAndControlRoomTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("christian", password="x")
        price()
        self.reservation = hold("0.8")
        budget.mark_uncertain(self.reservation, "connection")

    def test_reconciliation_is_audited_and_done_once(self):
        ai_budget.reconcile(self.reservation.pk, Decimal("0.25"), by_user=self.user)
        self.assertEqual(AuditEntry.objects.filter(action="ai.budget_reconciled").count(), 1)
        with self.assertRaises(ai_budget.ReconcileError):
            ai_budget.reconcile(self.reservation.pk, Decimal("0.25"), by_user=self.user)
        self.assertEqual(AiCall.objects.filter(error_type="reconciled").count(), 1)

    def test_amounts_are_checked(self):
        self.assertEqual(ai_budget.parse_amount("0,25"), Decimal("0.25"))
        for bad in ("abc", "-1", "nan"):
            with self.assertRaises(ai_budget.ReconcileError):
                ai_budget.parse_amount(bad)

    def test_the_control_room_shows_uncertain_costs_and_reconciles(self):
        self.client.force_login(self.user)
        page = self.client.get(reverse("web:control_room"))
        self.assertContains(page, "KI-Budget")
        self.assertContains(page, reverse("web:ai_budget_reconcile", args=[self.reservation.pk]))
        response = self.client.post(
            reverse("web:ai_budget_reconcile", args=[self.reservation.pk]), {"actual_eur": "0"}
        )
        self.assertEqual(response.status_code, 302)
        self.reservation.refresh_from_db()
        self.assertEqual(self.reservation.state, State.RECONCILED)
