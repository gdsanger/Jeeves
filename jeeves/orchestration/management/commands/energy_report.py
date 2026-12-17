from datetime import date

from django.core.management.base import BaseCommand, CommandError

from jeeves.orchestration import house


class Command(BaseCommand):
    help = (
        "Build (or rebuild) the energy report of a past month from Home Assistant, like the "
        "schedule jeeves:energy (ADR 0100). Without --month: last month."
    )

    def add_arguments(self, parser):
        parser.add_argument("--month", help="YYYY-MM, e.g. 2026-11")

    def handle(self, *args, **options):
        if options["month"]:
            try:
                year, month = (int(part) for part in options["month"].split("-"))
                day = date(year, month, 1)
            except ValueError as exc:
                raise CommandError("--month must look like 2026-11.") from exc
        else:
            day = house.due_month() or house.add_months(house.month_start(date.today()), -1)
        try:
            report = house.build(day)
        except house.EnergyError as exc:
            raise CommandError(f"Not built: {exc.reason}") from exc
        self.stdout.write(house.report_text(report))
