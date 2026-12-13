"""Restore a backup into a separate database to prove it works (ADR 0044, docs/backup.md).

Never touches the live database: the target must have a different name, and an existing
target is only replaced with ``--replace``.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from psycopg import sql

from jeeves.orchestration.backup import database_env
from jeeves.storage import backups as store

DB_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def check_tables() -> list[str]:
    """Tables whose row counts are printed as a plausibility check."""
    from django.contrib.auth import get_user_model

    from jeeves.audit.models import AuditEntry
    from jeeves.orchestration.models import BackupRun, Task, Todo

    models = (get_user_model(), AuditEntry, Task, Todo, BackupRun)
    return ["django_migrations", *(m._meta.db_table for m in models)]


class Command(BaseCommand):
    help = "Restore a database backup into a separate test database and print a short check."

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group()
        source.add_argument("--key", help="Object key in the backup bucket (default: newest).")
        source.add_argument("--file", help="Local backup file instead of downloading one.")
        parser.add_argument(
            "--identity", help="age identity file (private key) for an encrypted backup."
        )
        parser.add_argument("--target-db", default="jeeves_restore_test")
        parser.add_argument(
            "--replace", action="store_true", help="Drop the target database first if it exists."
        )
        parser.add_argument(
            "--drop-after", action="store_true", help="Drop the target database after the check."
        )

    def handle(self, *args, **options):
        target = options["target_db"]
        live = settings.DATABASES["default"]["NAME"]
        if not DB_NAME_RE.match(target):
            raise CommandError("--target-db: lowercase letters, digits and _ only.")
        if target == live:
            raise CommandError("Refusing to restore into the live database.")

        with tempfile.TemporaryDirectory(prefix="jeeves-restore-") as tmp:
            source = self._source(options, Path(tmp))
            dump = self._decrypt(source, options["identity"], Path(tmp))
            self._create(target, replace=options["replace"])
            self._restore(dump, target)
        self._check(target)
        if options["drop_after"]:
            self._drop(target)
            self.stdout.write(f"Dropped {target}.")

    def _source(self, options, tmp: Path) -> Path:
        if options["file"]:
            path = Path(options["file"])
            if not path.is_file():
                raise CommandError(f"No such file: {path}")
            self.stdout.write(f"Source: {path}")
            return path
        if not store.configured():
            raise CommandError("No backup bucket configured; use --file.")
        try:
            key = options["key"] or store.latest_key()
            if key is None:
                raise CommandError("No backup found in the bucket.")
            path = tmp / Path(key).name
            store.download(key, str(path))
        except store.BackupStoreError as exc:
            raise CommandError(f"{exc}. Download the file another way and use --file.") from exc
        self.stdout.write(f"Source: s3://{settings.JEEVES_BACKUP_S3_BUCKET}/{key}")
        return path

    def _decrypt(self, source: Path, identity: str | None, tmp: Path) -> Path:
        if source.suffix != ".age":
            return source
        if not identity:
            raise CommandError("The backup is encrypted: pass --identity <age key file>.")
        target = tmp / "jeeves.dump"
        self._run(
            ["age", "--decrypt", "--identity", identity, "--output", str(target), str(source)]
        )
        self.stdout.write("Decrypted.")
        return target

    def _admin(self):
        db = settings.DATABASES["default"]
        return psycopg.connect(
            dbname="postgres",
            host=db.get("HOST") or None,
            port=db.get("PORT") or None,
            user=db.get("USER") or None,
            password=db.get("PASSWORD") or None,
            autocommit=True,
        )

    def _create(self, target: str, *, replace: bool) -> None:
        with self._admin() as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", [target]
            ).fetchone()
            if exists and not replace:
                raise CommandError(f"Database {target} exists; pass --replace to drop it first.")
            if exists:
                conn.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target))
                )
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
        self.stdout.write(f"Created database {target}.")

    def _drop(self, target: str) -> None:
        with self._admin() as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(target))
            )

    def _restore(self, dump: Path, target: str) -> None:
        args, env = database_env()
        self._run(
            [
                "pg_restore",
                "--no-owner",
                "--no-privileges",
                "--exit-on-error",
                *args,
                "--dbname",
                target,
                str(dump),
            ],
            env,
        )
        self.stdout.write("Restored.")

    def _check(self, target: str) -> None:
        db = settings.DATABASES["default"]
        with psycopg.connect(
            dbname=target,
            host=db.get("HOST") or None,
            port=db.get("PORT") or None,
            user=db.get("USER") or None,
            password=db.get("PASSWORD") or None,
        ) as conn:
            tables = conn.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchone()[0]
            self.stdout.write(f"Tables: {tables}")
            for table in check_tables():
                found = conn.execute("SELECT to_regclass(%s)", [f"public.{table}"]).fetchone()[0]
                if found is None:
                    self.stdout.write(f"  {table}: missing")
                    continue
                count = conn.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
                ).fetchone()[0]
                self.stdout.write(f"  {table}: {count} rows")
            last = conn.execute("SELECT max(applied) FROM django_migrations").fetchone()[0]
            self.stdout.write(f"Last migration applied: {last}")

    def _run(self, command: list[str], env=None) -> None:
        try:
            subprocess.run(command, env=env, check=True, capture_output=True)
        except FileNotFoundError as exc:
            raise CommandError(f"{command[0]} is not installed.") from exc
        except subprocess.CalledProcessError as exc:
            tail = " ".join(exc.stderr.decode("utf-8", "replace").split())[-500:]
            raise CommandError(f"{command[0]} failed (exit {exc.returncode}): {tail}") from exc
