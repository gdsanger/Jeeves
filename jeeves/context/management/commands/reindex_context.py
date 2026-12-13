"""Embed everything that is still waiting, now, without the time budget of the scheduled job."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from jeeves.context import service


class Command(BaseCommand):
    help = "Checks the embedding host and embeds all pending chunks (ADR 0028)."

    def handle(self, *args, **options):
        pending = service.pending_embeddings()
        self.stdout.write(
            f"Model {settings.JEEVES_EMBEDDINGS_MODEL} at "
            f"{settings.JEEVES_EMBEDDINGS_BASE_URL or '(JEEVES_EMBEDDINGS_BASE_URL not set)'}"
        )
        self.stdout.write(f"{pending} chunks waiting.")
        error = service.check_embeddings()
        if error:
            raise CommandError(f"Embedding host check failed: {error}")
        done = 0
        while pending:
            done += service.reindex_pending(budget_seconds=120)
            left = service.pending_embeddings()
            if left == pending:
                raise CommandError(f"No progress; {left} chunks still waiting. Check AI calls.")
            pending = left
            self.stdout.write(f"{done} sources indexed, {pending} chunks waiting.")
        self.stdout.write(self.style.SUCCESS("All chunks embedded."))
