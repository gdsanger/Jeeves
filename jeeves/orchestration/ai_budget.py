"""The AI budget in the control room (ADR 0114).

Reads the reservation ledger of ``jeeves.ai.budget`` and offers the one operator action: close
an uncertain reservation with the cost the provider billed. No provider is called here, and a page
view never reconciles anything by itself.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from jeeves.ai import budget, gateway
from jeeves.ai.models import BudgetReservation
from jeeves.audit import service as audit


class ReconcileError(Exception):
    """The reservation cannot be reconciled; the message is for the person."""


def overview() -> dict:
    """Month figures, held and uncertain amounts, estimate against actual, month alerts."""
    data = budget.overview()
    data["strict"] = data["mode"] == budget.STRICT
    data["left"] = max(data["budget"] - data["booked"] - data["reserved"] - data["uncertain"], 0)
    return data


def parse_amount(raw: str) -> Decimal:
    try:
        amount = Decimal(str(raw).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ReconcileError(_("Der Betrag ist keine Zahl.")) from exc
    if not amount.is_finite() or amount < 0:
        raise ReconcileError(_("Der Betrag darf nicht negativ sein."))
    if amount >= 1_000_000 or amount.as_tuple().exponent < -6:
        raise ReconcileError(
            _("Bitte weniger als 1 Mio. Euro und höchstens sechs Nachkommastellen eingeben.")
        )
    return amount


@transaction.atomic
def reconcile(reservation_id: int, actual_eur: Decimal, *, by_user) -> BudgetReservation:
    """Close an uncertain reservation by a person's decision. ``actual_eur`` is what the
    provider's invoice shows for the call (zero if nothing was billed). Done once; a reservation
    that is already closed is refused."""
    budget.lock_ledger()
    reservation = BudgetReservation.objects.select_for_update().filter(pk=reservation_id).first()
    if reservation is None:
        raise ReconcileError(_("Diese Reservierung gibt es nicht."))
    if reservation.state not in (
        BudgetReservation.State.UNCERTAIN,
        BudgetReservation.State.ACTIVE,
    ):
        raise ReconcileError(_("Diese Reservierung ist schon abgeschlossen."))
    if (
        reservation.state == BudgetReservation.State.ACTIVE
        and reservation.created_at >= budget.stale_before()
    ):
        raise ReconcileError(_("Der Aufruf läuft noch."))
    gateway.reconcile_reservation(reservation.pk, actual_eur)
    reservation.refresh_from_db()
    audit.record(
        action="ai.budget_reconciled",
        on_behalf_of=by_user,
        actor_user=by_user,
        cost_eur=reservation.actual_eur,
        details={
            "reservation": reservation.pk,
            "kind": reservation.kind,
            "reserved_eur": str(reservation.reserved_eur),
            "actual_eur": str(reservation.actual_eur),
        },
    )
    return reservation
