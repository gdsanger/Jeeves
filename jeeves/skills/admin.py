from django.contrib import admin

from .models import SkillRun


@admin.register(SkillRun)
class SkillRunAdmin(admin.ModelAdmin):
    list_display = ["skill", "status", "category", "confidence", "cost_eur", "started_at"]
    list_filter = ["status", "skill", "category"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
