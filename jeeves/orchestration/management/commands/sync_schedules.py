from django.core.management.base import BaseCommand

from jeeves.orchestration.schedules import sync


class Command(BaseCommand):
    help = "Create or update the django-q schedules (system jobs and agent triggers)."

    def handle(self, *args, **options):
        created, updated, removed = sync()
        self.stdout.write(f"Schedules: {created} created, {updated} updated, {removed} removed.")
