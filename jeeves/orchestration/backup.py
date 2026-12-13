"""Database backup by the worker (ADR 0044).

``run_backup`` is the django-q entry point of the schedule ``jeeves:backup`` (daily, Europe/
Berlin). It runs ``pg_dump`` (custom format, compressed), encrypts the dump with ``age`` to the
public keys in ``JEEVES_BACKUP_AGE_RECIPIENTS``, uploads it to S3 under
``JEEVES_BACKUP_S3_PREFIX`` (``daily/``, plus ``weekly/`` once a week) and keeps the newest
``JEEVES_BACKUP_KEEP_DAILY``/``_WEEKLY`` files.

Invariants:

- The box never holds a key that can decrypt a backup: ``age`` encrypts to public keys only.
  Without a recipient the run fails unless ``JEEVES_BACKUP_ALLOW_UNENCRYPTED`` is set on
  purpose. A failure is louder than a silent plaintext copy of every mail and memory fact.
- ``BackupRun.status`` is the only state. Every way out of a run, including django-q's
  ``TimeoutException`` (a ``SystemExit`` subclass), ends in ``succeeded`` or ``failed``.
- A failure is logged at ERROR (Sentry, ADR 0039) and raised as a notice under "Braucht dich";
  the next success resolves it. Error texts are code-written plus a short technical tail;
  credentials never reach them (the password goes to ``pg_dump`` through ``PGPASSWORD``).
- Retention runs only after a successful upload and only deletes backup-named files.
- The job has its own timeout (schedule ``q_options``): every subprocess has a step timeout,
  and 2 x step + upload budget < task timeout < ``Q_CLUSTER["retry"]`` (contract test).
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django_q.exceptions import TimeoutException

from jeeves.audit import service as audit
from jeeves.core.principal import principal
from jeeves.storage import backups as store

from . import notices
from .models import BackupRun

logger = logging.getLogger(__name__)

NOTICE_SOURCE = "backup"
NOTICE_KEY = "failed"
STEP_LABELS = {
    "config": "Einrichtung unvollständig",
    "dump": "pg_dump fehlgeschlagen",
    "encrypt": "Verschlüsselung fehlgeschlagen",
    "upload": "Upload nach S3 fehlgeschlagen",
    "prune": "Aufräumen alter Sicherungen fehlgeschlagen",
    "timeout": "Zeitlimit überschritten",
    "interrupted": "Abgebrochen",
    "unexpected": "Unerwarteter Fehler",
}


class BackupFailed(Exception):
    def __init__(self, step: str, message: str):
        super().__init__(message)
        self.step = step


def database_env() -> tuple[list[str], dict[str, str]]:
    """Connection arguments for pg_dump/pg_restore; the password only in the environment."""
    db = settings.DATABASES["default"]
    args = []
    if db.get("HOST"):
        args += ["--host", str(db["HOST"])]
    if db.get("PORT"):
        args += ["--port", str(db["PORT"])]
    if db.get("USER"):
        args += ["--username", str(db["USER"])]
    env = {**os.environ, "PGCONNECT_TIMEOUT": "10"}
    if db.get("PASSWORD"):
        env["PGPASSWORD"] = str(db["PASSWORD"])
    return args, env


def _tail(text: bytes | str | None, limit: int = 300) -> str:
    if not text:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return " ".join(text.split())[-limit:]


def _run(step: str, command: list[str], env: dict[str, str] | None = None) -> None:
    try:
        subprocess.run(
            command,
            env=env,
            check=True,
            capture_output=True,
            timeout=settings.JEEVES_BACKUP_STEP_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise BackupFailed(step, f"{command[0]} is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupFailed(step, f"{command[0]} timed out") from exc
    except subprocess.CalledProcessError as exc:
        raise BackupFailed(
            step, f"{command[0]} exit {exc.returncode}: {_tail(exc.stderr)}"
        ) from exc


def dump(path: Path) -> None:
    args, env = database_env()
    db = settings.DATABASES["default"]
    _run(
        "dump",
        ["pg_dump", "--format=custom", "--compress=6", "--file", str(path), *args, db["NAME"]],
        env,
    )


def encrypt(source: Path, target: Path, recipients: list[str]) -> None:
    command = ["age", "--encrypt"]
    for recipient in recipients:
        command += ["--recipient", recipient]
    _run("encrypt", [*command, "--output", str(target), str(source)])


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def recipients() -> list[str]:
    found = [r.strip() for r in settings.JEEVES_BACKUP_AGE_RECIPIENTS if r.strip()]
    for recipient in found:
        if not recipient.startswith(("age1", "ssh-ed25519 ", "ssh-rsa ")):
            raise BackupFailed("config", "JEEVES_BACKUP_AGE_RECIPIENTS holds no age public key")
    if not found and not settings.JEEVES_BACKUP_ALLOW_UNENCRYPTED:
        raise BackupFailed("config", "JEEVES_BACKUP_AGE_RECIPIENTS is empty")
    return found


def weekly_due(names: list[str], now) -> bool:
    """A weekly copy is due when the newest weekly backup is six days old or there is none."""
    times = [t for t in (store.name_time(n) for n in names) if t]
    return not times or now - max(times) >= timedelta(days=6)


def _claim() -> BackupRun | None:
    """Start a run unless a fresh one is running. A stale ``running`` row is closed first."""
    stale_before = timezone.now() - timedelta(
        seconds=settings.Q_CLUSTER["retry"] + settings.JEEVES_RECOVERY_MARGIN_SECONDS
    )
    with transaction.atomic():
        running = BackupRun.objects.select_for_update().filter(status=BackupRun.Status.RUNNING)
        running.filter(started_at__lt=stale_before).update(
            status=BackupRun.Status.FAILED,
            finished_at=timezone.now(),
            error_step="interrupted",
            error="The run never finished (worker restarted?).",
        )
        if running.filter(started_at__gte=stale_before).exists():
            return None
        return BackupRun.objects.create()


def _fail(run: BackupRun, step: str, message: str) -> None:
    run.status = BackupRun.Status.FAILED
    run.finished_at = timezone.now()
    run.error_step = step
    run.error = message[:500]
    run.save()
    user = principal()
    notices.raise_internal(
        NOTICE_SOURCE,
        NOTICE_KEY,
        title="Datenbank-Sicherung fehlgeschlagen",
        reason=STEP_LABELS.get(step, step),
        detail=message[:300],
        on_behalf_of=user,
    )
    audit.record(
        action="orchestration.backup_failed",
        on_behalf_of=user,
        object_urn=run.urn,
        details={"step": step},
    )


def _succeed(run: BackupRun) -> None:
    run.status = BackupRun.Status.SUCCEEDED
    run.finished_at = timezone.now()
    run.save()
    notices.resolve_internal(NOTICE_SOURCE)
    audit.record(
        action="orchestration.backup_succeeded",
        on_behalf_of=principal(),
        object_urn=run.urn,
        details={
            "size": run.size,
            "encrypted": run.encrypted,
            "weekly": len(run.keys) > 1,
            "pruned": len(run.pruned),
        },
    )


def _execute(run: BackupRun, workdir: Path) -> None:
    keys = recipients()
    started = run.started_at
    plain = workdir / "jeeves.dump"
    dump(plain)
    if keys:
        final = workdir / "jeeves.dump.age"
        encrypt(plain, final, keys)
        plain.unlink()
    else:
        final = plain
    run.encrypted = bool(keys)
    run.size = final.stat().st_size
    run.sha256 = sha256_of(final)
    run.save(update_fields=["encrypted", "size", "sha256"])

    name = store.backup_name(started, encrypted=run.encrypted)
    try:
        s3 = store.client()
        run.keys = [store.upload(str(final), "daily", name, sha256=run.sha256, s3=s3)]
        if weekly_due(store.list_names("weekly", s3=s3), started):
            run.keys.append(store.upload(str(final), "weekly", name, sha256=run.sha256, s3=s3))
    except store.BackupStoreError as exc:
        raise BackupFailed("upload", str(exc)) from exc
    run.save(update_fields=["keys"])

    if settings.JEEVES_BACKUP_PRUNE:
        try:
            run.pruned = store.prune("daily", settings.JEEVES_BACKUP_KEEP_DAILY, s3=s3)
            run.pruned += store.prune("weekly", settings.JEEVES_BACKUP_KEEP_WEEKLY, s3=s3)
        except store.BackupStoreError as exc:
            raise BackupFailed("prune", str(exc)) from exc
        run.save(update_fields=["pruned"])


def run_backup() -> BackupRun | None:
    """django-q entry point (schedule ``jeeves:backup``). ``None`` when off or already running."""
    if not store.configured():
        return None
    run = _claim()
    if run is None:
        logger.warning("Backup skipped: another run is still in progress")
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="jeeves-backup-") as tmp:
            _execute(run, Path(tmp))
    except TimeoutException:
        # Escapes ``except Exception`` (SystemExit subclass). Leave a terminal state.
        _fail(run, "timeout", "The backup task hit its time limit.")
        logger.error("Backup failed: task timeout")
        raise
    except BackupFailed as exc:
        _fail(run, exc.step, str(exc))
        logger.error("Backup failed at step %s: %s", exc.step, exc)
        return run
    except Exception as exc:
        _fail(run, "unexpected", type(exc).__name__)
        logger.exception("Backup failed unexpectedly")
        return run
    _succeed(run)
    logger.info("Backup stored (%d bytes, %d pruned)", run.size or 0, len(run.pruned))
    return run


def status() -> dict:
    """For the systems panel: ``off`` (not set up), ``idle`` (never ran), ``ok`` or ``warn``.

    ``warn`` when the last finished run failed or the last success is older than
    ``JEEVES_BACKUP_STALE_HOURS``.
    """
    if not store.configured():
        return {"state": "off", "last_success": None}
    last_success = (
        BackupRun.objects.filter(status=BackupRun.Status.SUCCEEDED)
        .order_by("-finished_at")
        .values_list("finished_at", flat=True)
        .first()
    )
    last = (
        BackupRun.objects.exclude(status=BackupRun.Status.RUNNING).order_by("-started_at").first()
    )
    if last is None:
        state = "idle"
    elif last.status == BackupRun.Status.FAILED:
        state = "warn"
    elif last_success and timezone.now() - last_success > timedelta(
        hours=settings.JEEVES_BACKUP_STALE_HOURS
    ):
        state = "warn"
    else:
        state = "ok"
    return {"state": state, "last_success": last_success}
