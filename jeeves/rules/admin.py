from django.contrib import admin

from .models import Context, Rule


@admin.register(Context)
class ContextAdmin(admin.ModelAdmin):
    list_display = ["name", "slug"]


@admin.register(Rule)
class RuleAdmin(admin.ModelAdmin):
    list_display = ["name", "skill", "priority", "enabled"]
    list_filter = ["enabled", "skill"]
