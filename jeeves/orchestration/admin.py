from django.contrib import admin

from .models import Autonomy, BackupRun, Decision, Event, HealthCheck, Notice, SupportCase, Task


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "name", "origin", "status", "result_status", "created_at")
    list_filter = ("kind", "origin", "status")
    readonly_fields = [f.name for f in Task._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ("id", "source", "type", "external_id", "received_at")
    list_filter = ("source", "type")
    readonly_fields = [f.name for f in Event._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Autonomy)
class AutonomyAdmin(admin.ModelAdmin):
    list_display = ("paused", "changed_at", "changed_by")
    readonly_fields = ("paused", "changed_at", "changed_by")


@admin.register(Notice)
class NoticeAdmin(admin.ModelAdmin):
    list_display = ("id", "source", "title", "reason", "first_seen_at", "resolved_at")
    list_filter = ("source",)
    readonly_fields = [f.name for f in Notice._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(BackupRun)
class BackupRunAdmin(admin.ModelAdmin):
    list_display = ("started_at", "status", "size", "encrypted", "error_step")
    list_filter = ("status",)
    readonly_fields = [f.name for f in BackupRun._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SupportCase)
class SupportCaseAdmin(admin.ModelAdmin):
    """Read-only: cases are edited in the app (ADR 0057)."""

    list_display = ("id", "source_title", "assessment", "product", "status", "research")
    list_filter = ("status", "assessment", "research")
    readonly_fields = [f.name for f in SupportCase._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(HealthCheck)
class HealthCheckAdmin(admin.ModelAdmin):
    list_display = ("key", "label", "state", "reason", "since", "checked_at")
    list_filter = ("state",)
    readonly_fields = [f.name for f in HealthCheck._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Decision)
class DecisionAdmin(admin.ModelAdmin):
    """Rebuilt by code (ADR 0116): read-only here."""

    list_display = ("proposal", "skill", "version", "outcome", "execution", "proposed_at")
    list_filter = ("outcome", "execution", "link_known", "skill")
    readonly_fields = [f.name for f in Decision._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
