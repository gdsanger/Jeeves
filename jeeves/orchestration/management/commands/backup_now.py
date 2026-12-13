from django.core.management.base import BaseCommand, CommandError

from jeeves.orchestration.backup import run_backup


class Command(BaseCommand):
    help = "Run the database backup now, exactly like the schedule jeeves:backup (ADR 0044)."

    def handle(self, *args, **options):
        run = run_backup()
        if run is None:
            raise CommandError("Backup is not set up (no bucket) or another run is in progress.")
        if run.status != run.Status.SUCCEEDED:
            raise CommandError(f"Backup failed at step {run.error_step}: {run.error}")
        self.stdout.write(
            f"Backup stored: {', '.join(run.keys)} ({run.size} bytes, "
            f"{'encrypted' if run.encrypted else 'NOT encrypted'}, {len(run.pruned)} pruned)."
        )
