"""Send one test error to Sentry to check the setup (ADR 0039)."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Sendet einen Testfehler an Sentry, um die Einrichtung zu prüfen."

    def handle(self, *args, **options):
        if not settings.SENTRY_DSN:
            raise CommandError("SENTRY_DSN ist nicht gesetzt; Sentry ist aus.")

        import sentry_sdk

        try:
            raise RuntimeError("Jeeves Sentry check")
        except RuntimeError:
            event_id = sentry_sdk.capture_exception()
        sentry_sdk.flush(timeout=10)
        self.stdout.write(f"Testfehler gesendet: {event_id}")
