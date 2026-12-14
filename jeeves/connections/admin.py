"""Admin views. Interim UI until the app pages exist (K5)."""

from django import forms
from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from .catalogue import classify_tool, classify_tools
from .models import (
    Connection,
    Mailbox,
    MailMessage,
    OAuthGrant,
    SentMail,
    Tool,
    ToolInvocation,
)


class ConnectionForm(forms.ModelForm):
    new_secret = forms.CharField(
        label=_("Neues Geheimnis"),
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text=_("Wird verschlüsselt gespeichert und nie wieder angezeigt. Leer = unverändert."),
    )

    class Meta:
        model = Connection
        fields = ["name", "slug", "kind", "config", "daily_write_limit", "enabled"]


@admin.register(Connection)
class ConnectionAdmin(admin.ModelAdmin):
    form = ConnectionForm
    list_display = ["name", "kind", "enabled", "daily_write_limit", "has_secret"]

    @admin.display(boolean=True, description=_("Geheimnis gesetzt"))
    def has_secret(self, obj):
        return obj.has_secret

    def save_model(self, request, obj, form, change):
        secret = form.cleaned_data.get("new_secret")
        if secret:
            obj.set_secret(secret)
        super().save_model(request, obj, form, change)


@admin.register(Tool)
class ToolAdmin(admin.ModelAdmin):
    list_display = ["name", "connection", "classification", "classified_at", "removed_at"]
    list_filter = ["classification", "connection"]
    fields = [
        "connection",
        "name",
        "description",
        "input_schema",
        "classification",
        "target_args",
        "classified_at",
        "classified_by",
        "removed_at",
    ]
    readonly_fields = [
        "connection",
        "name",
        "description",
        "input_schema",
        "classified_at",
        "classified_by",
        "removed_at",
    ]

    actions = ["classify_read", "classify_write", "classify_blocked"]

    def has_add_permission(self, request):
        return False

    def _classify(self, request, queryset, classification):
        """Fallback bulk action; the app page is the normal way (ADR 0037)."""
        seen = {tool.pk: tool.schema_hash for tool in queryset}
        report = classify_tools(seen, classification, by_user=request.user)
        self.message_user(
            request,
            _("%(done)d eingestuft, %(skipped)d übersprungen.")
            % {"done": len(report.classified), "skipped": len(report.skipped)},
        )

    @admin.action(description=_("Ausgewählte als lesend einstufen"))
    def classify_read(self, request, queryset):
        self._classify(request, queryset, Tool.Classification.READ)

    @admin.action(description=_("Ausgewählte als schreibend einstufen"))
    def classify_write(self, request, queryset):
        self._classify(request, queryset, Tool.Classification.WRITE)

    @admin.action(description=_("Ausgewählte sperren"))
    def classify_blocked(self, request, queryset):
        self._classify(request, queryset, Tool.Classification.BLOCKED)

    def save_model(self, request, obj, form, change):
        classify_tool(
            obj,
            form.cleaned_data["classification"],
            by_user=request.user,
            target_args=form.cleaned_data.get("target_args") or [],
        )


@admin.register(ToolInvocation)
class ToolInvocationAdmin(admin.ModelAdmin):
    list_display = ["created_at", "connection", "tool_name", "is_write", "status", "error_type"]
    list_filter = ["status", "is_write", "connection"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Mailbox)
class MailboxAdmin(admin.ModelAdmin):
    list_display = [
        "address",
        "folder",
        "connection",
        "enabled",
        "watch_sent",
        "baseline_at",
        "last_sync_at",
    ]
    readonly_fields = ["sent_baseline_at", "sent_sync_error"]


@admin.register(MailMessage)
class MailMessageAdmin(admin.ModelAdmin):
    """Read-only: mail is recorded by the intake job, never by hand."""

    list_display = ["subject", "sender", "mailbox", "received_at", "status", "error_type"]
    list_filter = ["status", "mailbox"]
    readonly_fields = [f.name for f in MailMessage._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OAuthGrant)
class OAuthGrantAdmin(admin.ModelAdmin):
    """Read-only: tokens are never shown. Log in again from the app's connection page."""

    list_display = ["connection", "status", "expires_at", "error_type"]
    fields = ["connection", "status", "issuer", "client_id", "scope", "expires_at", "error_type"]
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(SentMail)
class SentMailAdmin(admin.ModelAdmin):
    """Read-only: sent mail is recorded from Sent Items; the person decides in the app."""

    list_display = ["subject", "recipient", "mailbox", "sent_at", "status", "reason"]
    list_filter = ["status", "reason", "mailbox"]
    readonly_fields = [f.name for f in SentMail._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
