from django.contrib import admin

from .models import AiCall, BudgetAlert, BudgetReservation, ModelPrice


@admin.register(ModelPrice)
class ModelPriceAdmin(admin.ModelAdmin):
    list_display = [
        "provider",
        "model",
        "valid_from",
        "currency",
        "input_per_mtok",
        "output_per_mtok",
        "per_request",
    ]
    list_filter = ["provider"]


@admin.register(AiCall)
class AiCallAdmin(admin.ModelAdmin):
    list_display = ["created_at", "provider", "model", "kind", "status", "skill", "cost_eur"]
    list_filter = ["status", "kind", "provider"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class _ReadOnlyAdmin(admin.ModelAdmin):
    """Ledger rows change only through the gateway; reconciling is done in the control room."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BudgetReservation)
class BudgetReservationAdmin(_ReadOnlyAdmin):
    list_display = ["created_at", "state", "kind", "model", "reserved_eur", "actual_eur", "skill"]
    list_filter = ["state", "kind", "priority"]


@admin.register(BudgetAlert)
class BudgetAlertAdmin(_ReadOnlyAdmin):
    list_display = ["month", "threshold", "spent_eur", "budget_eur", "created_at"]
