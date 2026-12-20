import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from jeeves.orchestration import commitment_candidates


class Command(BaseCommand):
    help = (
        "Compare stored promise suggestions with a hand-labelled set (ADR 0120). The file is a "
        'JSON list of {"source_urn": …, "expected": [{"direction": …, "quote": …}]}. Reports '
        "missed and incorrect suggestions; changes nothing."
    )

    def add_arguments(self, parser):
        parser.add_argument("labels")

    def handle(self, *args, **options):
        try:
            with open(options["labels"], encoding="utf-8") as handle:
                labels = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(str(exc)) from exc
        user = get_user_model().objects.get(username=settings.JEEVES_PRINCIPAL_USERNAME)
        report = commitment_candidates.pilot_report(labels, user)
        self.stdout.write(
            f"matched {report['matched']}, missed {len(report['missed'])}, "
            f"incorrect {len(report['incorrect'])}"
        )
        for row in report["missed"]:
            self.stdout.write(f"MISSED    {row['source_urn']} {row['direction']}: {row['quote']}")
        for row in report["incorrect"]:
            self.stdout.write(f"INCORRECT {row['source_urn']} {row['direction']}: {row['quote']}")
