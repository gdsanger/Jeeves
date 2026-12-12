from django.apps import AppConfig


class AuditConfig(AppConfig):
    name = "jeeves.audit"
    label = "jeeves_audit"
    verbose_name = "Audit log"
