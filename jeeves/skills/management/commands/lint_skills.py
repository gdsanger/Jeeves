from django.core.management.base import BaseCommand, CommandError

from jeeves.skills.definition import all_skill_folders, lint


class Command(BaseCommand):
    help = "Lint all skill definitions (same check as the loader and the MCP tools)."

    def handle(self, *args, **options):
        failed = 0
        folders = all_skill_folders()
        for folder in folders:
            problems = lint(folder)
            if problems:
                failed += 1
                for problem in problems:
                    self.stderr.write(f"{folder.name}: {problem}")
        if failed:
            raise CommandError(f"{failed} of {len(folders)} skills are invalid.")
        self.stdout.write(f"{len(folders)} skills OK.")
