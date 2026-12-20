import ast
import io
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_q.exceptions import TimeoutException

from jeeves.audit.models import AuditEntry
from jeeves.orchestration import backup, dashboard
from jeeves.orchestration.models import BackupRun, Notice
from jeeves.orchestration.schedules import sync, wanted
from jeeves.storage import backups as store

BACKUP = {
    "JEEVES_BACKUP_S3_BUCKET": "bucket",
    "JEEVES_BACKUP_S3_PREFIX": "jeeves/backups/",
    "JEEVES_BACKUP_AGE_RECIPIENTS": ["age1examplepublickey"],
    "JEEVES_BACKUP_KEEP_DAILY": 2,
    "JEEVES_BACKUP_KEEP_WEEKLY": 1,
    "JEEVES_BACKUP_PRUNE": True,
}


class FakePaginator:
    def __init__(self, s3):
        self.s3 = s3

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": k} for k in sorted(self.s3.objects) if k.startswith(Prefix)]}


class FakeS3:
    def __init__(self, objects=(), fail=None):
        self.objects = {k: b"x" for k in objects}
        self.fail = fail
        self.metadata = {}

    def _maybe_fail(self, action):
        if self.fail == action:
            error = Exception("https://secret@endpoint denied")
            error.response = {"Error": {"Code": "AccessDenied"}}
            raise error

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self._maybe_fail("upload")
        self.objects[key] = Path(path).read_bytes()
        self.metadata[key] = ExtraArgs["Metadata"]

    def get_paginator(self, name):
        self._maybe_fail("list")
        return FakePaginator(self)

    def delete_object(self, Bucket, Key):
        self._maybe_fail("delete")
        del self.objects[Key]

    def download_file(self, bucket, key, path):
        self._maybe_fail("download")
        Path(path).write_bytes(self.objects[key])


def fake_dump(path):
    Path(path).write_bytes(b"PGDMP fake dump")


def fake_encrypt(source, target, recipients):
    Path(target).write_bytes(b"age-encryption.org/v1 " + Path(source).read_bytes())


class NamingTests(SimpleTestCase):
    def test_name_is_utc_and_marks_encryption(self):
        at = datetime(2026, 12, 13, 3, 30, tzinfo=timezone.get_fixed_timezone(60))
        self.assertEqual(store.backup_name(at, encrypted=True), "jeeves-20261213T023000Z.dump.age")
        self.assertEqual(store.backup_name(at, encrypted=False), "jeeves-20261213T023000Z.dump")
        self.assertEqual(
            store.name_time("jeeves-20261213T023000Z.dump.age"),
            datetime(2026, 12, 13, 2, 30, tzinfo=UTC),
        )

    def test_prune_keeps_newest_and_never_touches_foreign_names(self):
        names = [
            "jeeves-20261210T023000Z.dump.age",
            "jeeves-20261212T023000Z.dump.age",
            "jeeves-20261211T023000Z.dump",
            "README.txt",
            "jeeves-latest.dump.age",
        ]
        self.assertEqual(
            store.to_prune(names, 2),
            ["jeeves-20261210T023000Z.dump.age"],
        )

    def test_prune_always_keeps_at_least_one(self):
        self.assertEqual(store.to_prune(["jeeves-20261210T023000Z.dump.age"], 0), [])

    @override_settings(JEEVES_BACKUP_S3_PREFIX="jeeves/backups")
    def test_prefix_gets_a_trailing_slash(self):
        self.assertEqual(store.key("daily", "n"), "jeeves/backups/daily/n")

    def test_weekly_due_after_six_days_or_when_none(self):
        now = datetime(2026, 12, 13, 2, 30, tzinfo=UTC)
        self.assertTrue(backup.weekly_due([], now))
        self.assertFalse(backup.weekly_due(["jeeves-20261210T023000Z.dump.age"], now))
        self.assertTrue(backup.weekly_due(["jeeves-20261207T023000Z.dump.age"], now))


class RecipientTests(SimpleTestCase):
    @override_settings(JEEVES_BACKUP_AGE_RECIPIENTS=[], JEEVES_BACKUP_ALLOW_UNENCRYPTED=False)
    def test_no_recipient_refuses(self):
        with self.assertRaises(backup.BackupFailed) as ctx:
            backup.recipients()
        self.assertEqual(ctx.exception.step, "config")

    @override_settings(JEEVES_BACKUP_AGE_RECIPIENTS=[], JEEVES_BACKUP_ALLOW_UNENCRYPTED=True)
    def test_unencrypted_only_on_purpose(self):
        self.assertEqual(backup.recipients(), [])

    @override_settings(JEEVES_BACKUP_AGE_RECIPIENTS=["AGE-SECRET-KEY-1ABC"])
    def test_private_key_is_not_a_recipient(self):
        with self.assertRaises(backup.BackupFailed):
            backup.recipients()


class DatabaseEnvTests(SimpleTestCase):
    def test_password_only_in_environment(self):
        db = {**settings.DATABASES["default"], "USER": "u", "PASSWORD": "pw-123", "HOST": "db"}
        with mock.patch.dict(settings.DATABASES, {"default": db}):
            args, env = backup.database_env()
        self.assertNotIn("pw-123", " ".join(args))
        self.assertEqual(env["PGPASSWORD"], "pw-123")
        self.assertEqual(args, ["--host", "db", "--port", str(db["PORT"]), "--username", "u"])


@override_settings(**BACKUP)
class RunBackupTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(settings.JEEVES_PRINCIPAL_USERNAME)
        patches = [
            mock.patch.object(backup, "dump", side_effect=fake_dump),
            mock.patch.object(backup, "encrypt", side_effect=fake_encrypt),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, s3):
        with mock.patch.object(store, "client", return_value=s3):
            return backup.run_backup()

    def test_success_uploads_encrypted_daily_and_first_weekly(self):
        s3 = FakeS3()
        run = self.run_with(s3)
        self.assertEqual(run.status, BackupRun.Status.SUCCEEDED)
        self.assertTrue(run.encrypted)
        self.assertEqual(len(run.keys), 2)
        self.assertTrue(run.keys[0].startswith("jeeves/backups/daily/jeeves-"))
        self.assertTrue(run.keys[1].startswith("jeeves/backups/weekly/jeeves-"))
        self.assertTrue(s3.objects[run.keys[0]].startswith(b"age-encryption.org"))
        self.assertEqual(s3.metadata[run.keys[0]]["sha256"], run.sha256)
        self.assertEqual(run.size, len(s3.objects[run.keys[0]]))
        entry = AuditEntry.objects.get(action="orchestration.backup_succeeded")
        self.assertEqual(entry.object_urn, str(run.urn))

    def test_retention_prunes_old_backups_but_not_other_files(self):
        # The weekly copy must be younger than six days whenever the test runs.
        yesterday = (timezone.now() - timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")
        weekly = f"jeeves/backups/weekly/jeeves-{yesterday}.dump.age"
        s3 = FakeS3(
            [
                "jeeves/backups/daily/jeeves-20261201T023000Z.dump.age",
                "jeeves/backups/daily/jeeves-20261202T023000Z.dump.age",
                "jeeves/backups/daily/notes.txt",
                weekly,
            ]
        )
        run = self.run_with(s3)
        self.assertEqual(run.status, BackupRun.Status.SUCCEEDED)
        self.assertEqual(len(run.keys), 1)  # weekly is one day old
        self.assertEqual(run.pruned, ["jeeves-20261201T023000Z.dump.age"])
        self.assertIn("jeeves/backups/daily/notes.txt", s3.objects)
        self.assertIn(weekly, s3.objects)

    @override_settings(JEEVES_BACKUP_PRUNE=False)
    def test_no_pruning_when_switched_off(self):
        s3 = FakeS3(
            [f"jeeves/backups/daily/jeeves-2026120{d}T023000Z.dump.age" for d in range(1, 5)]
        )
        run = self.run_with(s3)
        self.assertEqual(run.pruned, [])
        self.assertEqual(len([k for k in s3.objects if "/daily/" in k]), 5)

    def test_upload_failure_raises_notice_and_logs_error_without_secrets(self):
        with self.assertLogs("jeeves.orchestration.backup", "ERROR") as logs:
            run = self.run_with(FakeS3(fail="upload"))
        self.assertEqual(run.status, BackupRun.Status.FAILED)
        self.assertEqual(run.error_step, "upload")
        self.assertIn("AccessDenied", run.error)
        self.assertNotIn("secret", run.error)
        self.assertNotIn("secret", "".join(logs.output))
        notice = Notice.objects.get(source="backup", resolved_at__isnull=True)
        self.assertEqual(notice.reason, "Upload nach S3 fehlgeschlagen")
        self.assertEqual(notice.source_label, "Datensicherung")
        self.assertTrue(AuditEntry.objects.filter(action="orchestration.backup_failed").exists())

    def test_next_success_resolves_the_notice(self):
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            self.run_with(FakeS3(fail="upload"))
        self.run_with(FakeS3())
        self.assertFalse(Notice.objects.filter(source="backup", resolved_at__isnull=True).exists())

    def test_dismissed_notice_comes_back_after_a_success_and_a_new_failure(self):
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            self.run_with(FakeS3(fail="upload"))
        Notice.objects.filter(source="backup").update(dismissed_at=timezone.now())
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            self.run_with(FakeS3(fail="upload"))
        self.assertIsNotNone(Notice.objects.get(source="backup").dismissed_at)
        self.run_with(FakeS3())
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            self.run_with(FakeS3(fail="upload"))
        notice = Notice.objects.get(source="backup")
        self.assertIsNone(notice.dismissed_at)
        self.assertIsNone(notice.resolved_at)

    def test_prune_failure_counts_as_failure(self):
        s3 = FakeS3([f"jeeves/backups/daily/jeeves-2026120{d}T023000Z.dump.age" for d in (1, 2)])
        s3.fail = "delete"
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            run = self.run_with(s3)
        self.assertEqual(run.error_step, "prune")
        self.assertEqual(len(run.keys), 2)  # the new backup itself is stored

    @override_settings(JEEVES_BACKUP_AGE_RECIPIENTS=[])
    def test_missing_recipient_fails_before_dumping(self):
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            run = self.run_with(FakeS3())
        self.assertEqual(run.error_step, "config")
        backup.dump.assert_not_called()

    def test_dump_failure(self):
        backup.dump.side_effect = backup.BackupFailed("dump", "pg_dump exit 1: connection refused")
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            run = self.run_with(FakeS3())
        self.assertEqual(run.error_step, "dump")
        self.assertEqual(Notice.objects.get(source="backup").reason, "pg_dump fehlgeschlagen")

    def test_timeout_leaves_terminal_state_and_reraises(self):
        backup.dump.side_effect = TimeoutException("timeout")
        with (
            self.assertRaises(TimeoutException),
            self.assertLogs("jeeves.orchestration.backup", "ERROR"),
        ):
            self.run_with(FakeS3())
        run = BackupRun.objects.get()
        self.assertEqual(run.status, BackupRun.Status.FAILED)
        self.assertEqual(run.error_step, "timeout")

    def test_unexpected_error_is_terminal(self):
        backup.dump.side_effect = RuntimeError("boom")
        with self.assertLogs("jeeves.orchestration.backup", "ERROR"):
            run = self.run_with(FakeS3())
        self.assertEqual(run.status, BackupRun.Status.FAILED)
        self.assertEqual(run.error, "RuntimeError")

    def test_running_backup_is_not_started_twice(self):
        BackupRun.objects.create()
        with self.assertLogs("jeeves.orchestration.backup", "WARNING"):
            self.assertIsNone(self.run_with(FakeS3()))

    def test_stale_running_backup_is_closed_and_a_new_one_runs(self):
        stale = BackupRun.objects.create(started_at=timezone.now() - timedelta(hours=2))
        run = self.run_with(FakeS3())
        self.assertEqual(run.status, BackupRun.Status.SUCCEEDED)
        stale.refresh_from_db()
        self.assertEqual(stale.status, BackupRun.Status.FAILED)
        self.assertEqual(stale.error_step, "interrupted")

    @override_settings(JEEVES_BACKUP_S3_BUCKET="")
    def test_off_without_bucket(self):
        self.assertIsNone(backup.run_backup())
        self.assertFalse(BackupRun.objects.exists())

    def test_backup_now_command(self):
        out = io.StringIO()
        with mock.patch.object(store, "client", return_value=FakeS3()):
            call_command("backup_now", stdout=out)
        self.assertIn("encrypted", out.getvalue())
        with (
            mock.patch.object(store, "client", return_value=FakeS3(fail="upload")),
            self.assertLogs("jeeves.orchestration.backup", "ERROR"),
            self.assertRaises(CommandError),
        ):
            call_command("backup_now", stdout=out)


@override_settings(**BACKUP)
class BackupStatusTests(TestCase):
    def test_states(self):
        self.assertEqual(backup.status()["state"], "idle")
        BackupRun.objects.create(status=BackupRun.Status.SUCCEEDED, finished_at=timezone.now())
        self.assertEqual(backup.status()["state"], "ok")
        BackupRun.objects.create(
            status=BackupRun.Status.FAILED, started_at=timezone.now() + timedelta(seconds=1)
        )
        self.assertEqual(backup.status()["state"], "warn")
        self.assertIsNotNone(backup.status()["last_success"])

    def test_old_success_is_a_warning(self):
        old = timezone.now() - timedelta(hours=settings.JEEVES_BACKUP_STALE_HOURS + 1)
        BackupRun.objects.create(status=BackupRun.Status.SUCCEEDED, started_at=old, finished_at=old)
        self.assertEqual(backup.status()["state"], "warn")

    @override_settings(JEEVES_BACKUP_S3_BUCKET="")
    def test_off_without_bucket(self):
        self.assertEqual(backup.status()["state"], "off")

    def test_systems_panel_carries_backup(self):
        self.assertIn("backup", dashboard.systems())

    def test_home_shows_backup_line(self):
        user = get_user_model().objects.create_user(settings.JEEVES_PRINCIPAL_USERNAME)
        self.client.force_login(user)
        # The backup line lives in the control room's "Systeme" section (ADR 0122).
        response = self.client.get(reverse("web:control_room"))
        self.assertContains(response, "Datensicherung")
        self.assertContains(response, "noch keine")


class BackupScheduleTests(TestCase):
    def test_daily_cron_with_own_timeout(self):
        entry = wanted()["jeeves:backup"]
        self.assertEqual(entry["func"], "jeeves.orchestration.backup.run_backup")
        self.assertEqual(entry["cron"], settings.JEEVES_BACKUP_CRON)
        kwargs = ast.literal_eval(entry["kwargs"])
        self.assertEqual(kwargs["q_options"]["timeout"], settings.JEEVES_BACKUP_TASK_TIMEOUT)

    def test_sync_stores_the_timeout_and_clears_it_elsewhere(self):
        from django_q.models import Schedule

        sync()
        self.assertIn("timeout", Schedule.objects.get(name="jeeves:backup").kwargs)
        self.assertIsNone(Schedule.objects.get(name="jeeves:recover").kwargs)


@override_settings(**BACKUP)
class RestoreCommandTests(TestCase):
    def test_refuses_the_live_database(self):
        with self.assertRaisesMessage(CommandError, "live database"):
            call_command("restore_backup", "--target-db", settings.DATABASES["default"]["NAME"])

    def test_refuses_odd_database_names(self):
        with self.assertRaises(CommandError):
            call_command("restore_backup", "--target-db", 'x"; drop')

    def test_encrypted_backup_needs_an_identity(self):
        s3 = FakeS3(["jeeves/backups/daily/jeeves-20261212T023000Z.dump.age"])
        with (
            mock.patch.object(store, "client", return_value=s3),
            self.assertRaisesMessage(CommandError, "--identity"),
        ):
            call_command("restore_backup", stdout=io.StringIO())

    def test_download_denied_points_to_file_option(self):
        s3 = FakeS3(["jeeves/backups/daily/jeeves-20261212T023000Z.dump.age"], fail="download")
        with (
            mock.patch.object(store, "client", return_value=s3),
            self.assertRaisesMessage(CommandError, "--file"),
        ):
            call_command("restore_backup", stdout=io.StringIO())

    def test_latest_key_spans_daily_and_weekly(self):
        s3 = FakeS3(
            [
                "jeeves/backups/daily/jeeves-20261211T023000Z.dump.age",
                "jeeves/backups/weekly/jeeves-20261212T023000Z.dump.age",
            ]
        )
        self.assertEqual(
            store.latest_key(s3=s3), "jeeves/backups/weekly/jeeves-20261212T023000Z.dump.age"
        )


TOOLS = all(shutil.which(t) for t in ("pg_dump", "pg_restore", "age", "age-keygen"))


@override_settings(**BACKUP)
class RealDumpAndRestoreTests(TestCase):
    """pg_dump -> age -> restore_backup with the real tools, when they are installed."""

    def setUp(self):
        if not TOOLS:
            self.skipTest("pg_dump, pg_restore, age or age-keygen not installed")
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_encrypted_dump_restores_into_a_separate_database(self):
        identity = self.tmp / "key.txt"
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
        public = subprocess.run(
            ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
        ).stdout.strip()
        plain, encrypted = self.tmp / "d.dump", self.tmp / "jeeves.dump.age"
        try:
            backup.dump(plain)
        except backup.BackupFailed as exc:
            self.skipTest(f"pg_dump cannot reach the test database: {exc}")
        backup.encrypt(plain, encrypted, [public])
        self.assertTrue(encrypted.read_bytes().startswith(b"age-encryption.org"))

        out = io.StringIO()
        call_command(
            "restore_backup",
            "--file",
            str(encrypted),
            "--identity",
            str(identity),
            "--target-db",
            "jeeves_restore_selftest",
            "--replace",
            "--drop-after",
            stdout=out,
        )
        self.assertIn("Restored.", out.getvalue())
        self.assertIn("django_migrations:", out.getvalue())
        self.assertIn("Dropped jeeves_restore_selftest", out.getvalue())
