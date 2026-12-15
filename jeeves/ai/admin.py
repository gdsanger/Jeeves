from django.contrib import admin

from .models import AiCall, ModelPrice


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
