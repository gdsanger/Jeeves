"""Read-only admin: the index is written only through ``jeeves.context.service``."""

from django.contrib import admin

from .models import Source, SyncState


class ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Source)
class SourceAdmin(ReadOnly):
    list_display = ("title", "kind", "status", "indexed_at")
    list_filter = ("kind", "status")
    search_fields = ("title", "urn")


@admin.register(SyncState)
class SyncStateAdmin(ReadOnly):
    list_display = ("connection", "documents", "last_sync_at", "last_full_at", "error_type")
