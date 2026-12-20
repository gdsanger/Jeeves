from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from jeeves.orchestration import decisions


class Command(BaseCommand):
    help = "Rebuild decisions by skill version for proposals of the last N days (ADR 0116)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=decisions.REBUILD_DAYS)

    def handle(self, *args, **options):
        now = timezone.now()
        count = decisions.rebuild(now - timedelta(days=options["days"]), now + timedelta(seconds=1))
        self.stdout.write(f"{count} decisions rebuilt.")
