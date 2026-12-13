# ADR 0044: Database backup by the worker, age-encrypted, to S3

- Status: Accepted
- Date: 2026-12-13
- Refines: ADR 0002, ADR 0014, ADR 0031, ADR 0036, ADR 0039

## Context

The database volume on the Linux box was the only copy of everything Jeeves knows: audit log,
memory, todos, mail records, connection secrets (encrypted) and the context index. No cron jobs
on the host (ADR 0002), files go to the shared S3 of KiGis (ADR 0014). The database holds mail
text and personal facts, so a backup that leaves the box must not be readable by whoever gets
hold of the bucket or the box.

## Decision

- The django-q worker backs up the database itself: schedule `jeeves:backup`, daily at
  `JEEVES_BACKUP_CRON` (default 03:30 Europe/Berlin), function
  `jeeves.orchestration.backup.run_backup`. Manual run: `manage.py backup_now`.
- `pg_dump --format=custom --compress=6` in the worker image. The image installs
  `postgresql-client-<PG_MAJOR>` from the PostgreSQL apt repository; `PG_MAJOR` (default 16) is
  one knob in `deploy/compose.yaml` for the server image and the client.
- Encryption with `age` to public keys (`JEEVES_BACKUP_AGE_RECIPIENTS`). The private key never
  lives on the box; it is kept offline (password manager) and only handed to
  `restore_backup` for a restore. Without a recipient the run fails, unless
  `JEEVES_BACKUP_ALLOW_UNENCRYPTED` is set on purpose.
- Upload to S3 under `JEEVES_BACKUP_S3_PREFIX` (default `jeeves/backups/`), `daily/` every run
  and additionally `weekly/` when the newest weekly copy is six days old or missing. Bucket,
  endpoint and region default to the upload settings; own credentials are optional and
  recommended. The SHA-256 of the stored file is kept as object metadata and on the run.
- Retention by count after a successful upload: newest `JEEVES_BACKUP_KEEP_DAILY` (14) and
  `JEEVES_BACKUP_KEEP_WEEKLY` (8). Only names matching the backup pattern are deleted. With
  `JEEVES_BACKUP_PRUNE=false` an S3 lifecycle rule on the two prefixes does it instead, and the
  key needs no delete right.
- State lives in `BackupRun` (`running`, `succeeded`, `failed`). Every exit, including
  django-q's `TimeoutException`, ends in a terminal state; a `running` row older than
  `Q_CLUSTER["retry"]` plus margin counts as interrupted.
- A failure is logged at ERROR (reaches Sentry, ADR 0039) and raised as an internal notice
  (source `backup`) under "Braucht dich"; the next success resolves it. The systems panel shows
  the last successful backup (yellow after a failure or after `JEEVES_BACKUP_STALE_HOURS`).
- The backup job has its own task timeout (`JEEVES_BACKUP_TASK_TIMEOUT`, passed through the
  schedule's `q_options`), since a dump cannot stop after a time budget like bulk sync work.
  Every subprocess has a step timeout; 2 x step + upload budget < task timeout <
  `Q_CLUSTER["retry"]` (contract test).
- `manage.py restore_backup` restores a backup (newest in the bucket, a key, or a local file)
  into a separate database, refuses the live one and prints a plausibility check.

Not chosen:
- Fernet with `JEEVES_ENCRYPTION_KEYS`, because that key sits in the same env file on the box:
  anyone who can read the box can read every backup, and losing the box loses key and data
  together. Fernet also needs the whole dump in memory.
- A sidecar container or host cron, because ADR 0002 keeps scheduled work in django-q and the
  worker already has Sentry, notices and the systems panel.
- Debian's own `postgresql-client`, because its major version follows the distribution, not
  the server.

## Consequences

- The private age key is a second thing to keep safe next to `JEEVES_ENCRYPTION_KEYS`; without
  it no backup can be restored.
- A restore test is a manual step (`docs/backup.md`); it is not scheduled.
- Large databases make the worker busy for minutes once a night (one of two worker slots).
