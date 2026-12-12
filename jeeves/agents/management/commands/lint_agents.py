from django.core.management.base import BaseCommand, CommandError

from jeeves.agents.definition import all_agent_folders, lint


class Command(BaseCommand):
    help = "Lint all agent definitions (same check as the loader)."

    def handle(self, *args, **options):
        failed = 0
        folders = all_agent_folders()
        for folder in folders:
            problems = lint(folder)
            if problems:
                failed += 1
                for problem in problems:
                    self.stderr.write(f"{folder.name}: {problem}")
        if failed:
            raise CommandError(f"{failed} of {len(folders)} agents are invalid.")
        self.stdout.write(f"{len(folders)} agents OK.")
