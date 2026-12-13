# Database backup

The worker backs up the database every night (ADR 0044): `pg_dump` → `age` → S3. This page
covers setup, a manual run and the restore test. Commands use the alias from
[`deployment.md`](deployment.md):

```bash
cd /srv/jeeves/app
alias jc='sudo -u jeeves docker compose -f deploy/compose.yaml --env-file /etc/jeeves/jeeves.env'
```

## 1. Key pair (once, not on the box)

On your own machine (`brew install age`, `apt install age`):

```bash
age-keygen -o jeeves-backup.key     # private key: password manager, never on the box
age-keygen -y jeeves-backup.key     # prints the public key: age1…
```

## 2. S3 access

The backup uses the upload bucket (`JEEVES_S3_*`) unless `JEEVES_BACKUP_S3_*` says otherwise.
Recommended: an own access key that may only touch the backup prefix, for example (AWS/MinIO
policy syntax):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": "arn:aws:s3:::BUCKET",
     "Condition": {"StringLike": {"s3:prefix": ["jeeves/backups/*"]}}},
    {"Effect": "Allow", "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
     "Resource": "arn:aws:s3:::BUCKET/jeeves/backups/*"}
  ]
}
```

Without `s3:DeleteObject`: set `JEEVES_BACKUP_PRUNE=false` and add lifecycle rules instead
(`jeeves/backups/daily/` expire after 15 days, `jeeves/backups/weekly/` after 57 days). Then a
compromised box cannot delete existing backups. Without `s3:GetObject` the restore command
cannot download; fetch the file another way and use `--file`.

## 3. Settings in `/etc/jeeves/jeeves.env`

```bash
JEEVES_BACKUP_S3_BUCKET=…             # empty: JEEVES_S3_BUCKET
JEEVES_BACKUP_S3_PREFIX=jeeves/backups/
JEEVES_BACKUP_S3_ENDPOINT_URL=…       # empty: JEEVES_S3_ENDPOINT_URL
JEEVES_BACKUP_S3_REGION=…             # empty: JEEVES_S3_REGION
JEEVES_BACKUP_S3_ACCESS_KEY_ID=…      # empty: AWS_ACCESS_KEY_ID
JEEVES_BACKUP_S3_SECRET_ACCESS_KEY=…
JEEVES_BACKUP_AGE_RECIPIENTS=age1…    # public key from step 1, comma-separated for several
# optional: JEEVES_BACKUP_CRON="30 3 * * *", JEEVES_BACKUP_KEEP_DAILY=14,
#           JEEVES_BACKUP_KEEP_WEEKLY=8, JEEVES_BACKUP_PRUNE=true
```

Then `jc up -d --force-recreate worker web` (a changed `JEEVES_BACKUP_CRON` needs
`jc run --rm migrate`, which runs `sync_schedules`).

## 4. First run and checks

```bash
jc exec worker python manage.py backup_now
```

It prints the stored object keys, the size and whether the file is encrypted. The home page
shows "Datensicherung · <time of the last success>" in the systems panel; a failure appears
under "Braucht dich" (source "Datensicherung") and in Sentry, and disappears with the next
success. History: Admin → Orchestration → Datensicherungen.

## 5. Restore test

Copy the private key to the box only for the test, readable by the container user (uid 10001),
and remove it afterwards:

```bash
sudo install -m 0400 -o 10001 jeeves-backup.key /tmp/jeeves-backup.key
jc run --rm -v /tmp/jeeves-backup.key:/tmp/key:ro worker \
  python manage.py restore_backup --identity /tmp/key --replace --drop-after
sudo shred -u /tmp/jeeves-backup.key
```

`restore_backup` downloads the newest backup (or `--key daily/…`, or `--file <path>`), decrypts
it, creates the database `jeeves_restore_test` (`--target-db` to change) next to the live one,
restores into it and prints the number of tables, row counts of a few core tables and the last
applied migration. It refuses the live database. Leave out `--drop-after` to look around in the
test database (`jc exec db psql -U jeeves jeeves_restore_test`).

## 6. Disaster recovery

New box: set up as in `deployment.md`, restore `/etc/jeeves/jeeves.env` (with the original
`JEEVES_ENCRYPTION_KEYS`, otherwise stored connection secrets stay unreadable), start only
`db`, then:

```bash
age --decrypt -i jeeves-backup.key -o jeeves.dump jeeves-<timestamp>.dump.age
jc cp jeeves.dump db:/tmp/jeeves.dump
jc exec db pg_restore -U jeeves -d jeeves --clean --if-exists --no-owner /tmp/jeeves.dump
```

Then deploy as usual (`deploy/deploy.sh <ref>`).
