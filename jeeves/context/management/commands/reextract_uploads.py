"""Read uploads again whose format Jeeves has learned to read since they were stored."""

from django.core.management.base import BaseCommand

from jeeves.context import service
from jeeves.context.models import Source


class Command(BaseCommand):
    help = (
        "Extracts the text of uploads that are indexed without text although their format is "
        "readable now (spreadsheets ADR 0066, mail files ADR 0071). Embeddings follow with "
        "the reindex job. "
        "Runs with every deploy; a run without candidates reads nothing."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only list the uploads.")

    def handle(self, *args, dry_run=False, **options):
        found = indexed = 0
        for upload in service.reextract_candidates():
            found += 1
            if dry_run:
                self.stdout.write(f"{upload.urn} {upload.original_name}")
                continue
            try:
                source = service.index_upload(upload, embed=False)
            except Exception as exc:  # noqa: BLE001 - runs in the deploy; never block it
                self.stdout.write(f"{upload.urn} {upload.original_name}: {type(exc).__name__}")
                continue
            if source.status == Source.Status.FAILED:
                self.stdout.write(f"{upload.urn} {upload.original_name}: {source.error_type}")
            elif source.status != Source.Status.EMPTY:
                indexed += 1
        self.stdout.write(f"{found} uploads without text in a readable format, {indexed} indexed.")
