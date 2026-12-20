"""Export the capability catalogue as JSON for people and downstream consumers."""

import json

from django.core.management.base import BaseCommand, CommandError

from jeeves.orchestration import capabilities


class Command(BaseCommand):
    help = "Export product capabilities and the status of their declared local prerequisites."

    def add_arguments(self, parser):
        parser.add_argument(
            "--check", action="store_true", help="Validate the shipped definitions."
        )

    def handle(self, *args, **options):
        try:
            if options["check"]:
                return f"{len(capabilities.load())} capabilities OK."
            return json.dumps(capabilities.snapshot(), ensure_ascii=False, indent=2)
        except capabilities.InvalidCatalogue as exc:
            raise CommandError(str(exc)) from exc
