"""Hide mail the triage sorted as advertising, spam or a routine notice (ADR 0072)."""

from django.core.management.base import BaseCommand

from jeeves.orchestration import noise


class Command(BaseCommand):
    help = (
        "Hides from the context every mail whose latest triage sorted it as advertising, spam "
        "or a routine notice: no embeddings, no search hit; the mailbox is not touched. "
        "Runs with every deploy; a mail a person kept or reclassified is left alone."
    )

    def handle(self, *args, **options):
        try:
            hidden = noise.sweep()
        except Exception as exc:  # noqa: BLE001 - runs in the deploy; never block it
            self.stdout.write(f"exclude_noise: {type(exc).__name__}")
            return
        self.stdout.write(f"{hidden} Mail(s) aus dem Kontext ausgeblendet.")
