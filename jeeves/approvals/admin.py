from django.contrib import admin

from .models import ActionExecution, Proposal


class ExecutionInline(admin.TabularInline):
    model = ActionExecution
    extra = 0
    can_delete = False
    readonly_fields = ["index", "name", "status", "error_type", "started_at", "finished_at"]


@admin.register(Proposal)
class ProposalAdmin(admin.ModelAdmin):
    """Read-only; deciding happens in the app's inbox."""

    list_display = ["title", "skill", "category", "status", "created_at", "expires_at"]
    list_filter = ["status", "category", "skill"]
    inlines = [ExecutionInline]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
