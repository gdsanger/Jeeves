from django.contrib import admin

from .models import AuditEntry


@admin.register(AuditEntry)
class AuditEntryAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor_type", "on_behalf_of", "action", "object_urn", "outcome")
    list_filter = ("actor_type", "outcome")
    search_fields = ("action", "object_urn", "skill")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
