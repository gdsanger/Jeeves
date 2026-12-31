"""Give uploads stored before ADR 0147 the date their document carries."""

from django.core.management.base import BaseCommand

from jeeves.context import service


class Command(BaseCommand):
    help = (
        "Sets the document date of uploads that have none yet: from the archive entry, else "
        "from the indexed text, by code and without a model. A date a person set or cleared "
        "is never touched. Runs with every deploy."
    )

    def handle(self, *args, **options):
        looked, dated = service.backfill_document_dates()
        self.stdout.write(f"{looked} uploads without a document date, {dated} dated.")
