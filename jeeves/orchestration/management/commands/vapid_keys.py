"""Print a new VAPID key pair for web push (ADR 0082)."""

from django.core.management.base import BaseCommand

from jeeves.connections.webpush import generate_keys


class Command(BaseCommand):
    help = "Print a new VAPID key pair for /etc/jeeves/jeeves.env (web push, ADR 0082)."

    def handle(self, *args, **options):
        public, private = generate_keys()
        self.stdout.write(f"JEEVES_VAPID_PUBLIC_KEY={public}")
        self.stdout.write(f"JEEVES_VAPID_PRIVATE_KEY={private}")
        self.stdout.write("JEEVES_VAPID_SUBJECT=mailto:<an address of yours>")
        self.stderr.write(
            "Keep the private key secret. A new pair invalidates every device subscription: "
            "each device has to switch notifications on again."
        )
