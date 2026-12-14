from django.core.management.base import BaseCommand

from jeeves.orchestration import health


class Command(BaseCommand):
    help = "Run the health checks now, exactly like the schedule jeeves:health (ADR 0081)."

    def handle(self, *args, **options):
        counts = health.run()
        for row in health.overview()["rows"]:
            line = f"{row.state.upper():5}  {row.label}: {row.reason}"
            if row.detail:
                line += f" · {row.detail}"
            self.stdout.write(line)
        self.stdout.write(
            f"{counts['error']} errors, {counts['warn']} warnings, {counts['ok']} ok; "
            f"{counts['notified']} notices raised."
        )
