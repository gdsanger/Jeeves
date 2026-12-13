import json

from django.contrib import admin

from .models import Context, Rule


@admin.register(Context)
class ContextAdmin(admin.ModelAdmin):
    list_display = ["name", "slug"]


@admin.register(Rule)
class RuleAdmin(admin.ModelAdmin):
    list_display = ["name", "skill", "priority", "enabled"]
    list_filter = ["enabled", "skill"]

    def get_changeform_initial_data(self, request):
        """Prefill from the query string (e.g. the "Regel anlegen" link on a proposal); the
        JSON fields arrive as text and are parsed, so the form does not quote them again."""
        initial = super().get_changeform_initial_data(request)
        for key in ("conditions", "effect"):
            if isinstance(initial.get(key), str):
                try:
                    initial[key] = json.loads(initial[key])
                except ValueError:
                    initial.pop(key)
        return initial
