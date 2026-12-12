"""Read-only admin: memory is written only through ``jeeves.memory.service`` (the app)."""

from django.contrib import admin

from .models import Experience, Fact


class ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Fact)
class FactAdmin(ReadOnly):
    list_display = ("text", "status", "origin", "created_at")
    list_filter = ("status", "origin")


@admin.register(Experience)
class ExperienceAdmin(ReadOnly):
    list_display = ("skill", "updated_at")
