"""Object storage for database backups (ADR 0044).

Backups are not uploads: they bypass ``jeeves.storage.service.store`` (no ``Upload`` row, no
de-duplication) and live under their own prefix, ideally with their own credentials. This
module only moves files; dumping, encrypting and the schedule live in
``jeeves.orchestration.backup``.

Layout under ``JEEVES_BACKUP_S3_PREFIX``::

    daily/jeeves-20261213T023000Z.dump.age
    weekly/jeeves-20261213T023000Z.dump.age

Retention keeps the newest N files per kind and only ever deletes names that match the backup
pattern, so nothing else under the prefix can be removed by mistake.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from django.conf import settings

KINDS = ("daily", "weekly")
NAME_RE = re.compile(r"^jeeves-(\d{8}T\d{6}Z)\.dump(\.age)?$")


class BackupStoreError(Exception):
    pass


def configured() -> bool:
    return bool(settings.JEEVES_BACKUP_S3_BUCKET)


def backup_name(at: datetime, *, encrypted: bool) -> str:
    stamp = at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"jeeves-{stamp}.dump" + (".age" if encrypted else "")


def name_time(name: str) -> datetime | None:
    match = NAME_RE.match(name)
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def to_prune(names: list[str], keep: int) -> list[str]:
    """Backup names beyond the newest ``keep``. Foreign names are never returned."""
    ours = sorted((n for n in names if NAME_RE.match(n)), reverse=True)
    return ours[max(keep, 1) :]


def _prefix(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(kind)
    base = settings.JEEVES_BACKUP_S3_PREFIX
    if base and not base.endswith("/"):
        base += "/"
    return f"{base}{kind}/"


def key(kind: str, name: str) -> str:
    return _prefix(kind) + name


def client():
    import boto3
    from botocore.config import Config

    options = {
        "config": Config(
            connect_timeout=10, read_timeout=60, retries={"max_attempts": 3, "mode": "standard"}
        )
    }
    if settings.JEEVES_BACKUP_S3_ENDPOINT_URL:
        options["endpoint_url"] = settings.JEEVES_BACKUP_S3_ENDPOINT_URL
    if settings.JEEVES_BACKUP_S3_REGION:
        options["region_name"] = settings.JEEVES_BACKUP_S3_REGION
    if settings.JEEVES_BACKUP_S3_ACCESS_KEY_ID:
        options["aws_access_key_id"] = settings.JEEVES_BACKUP_S3_ACCESS_KEY_ID
        options["aws_secret_access_key"] = settings.JEEVES_BACKUP_S3_SECRET_ACCESS_KEY
    return boto3.client("s3", **options)


def _wrap(action: str, exc: Exception) -> BackupStoreError:
    # Only the error class and code: messages may carry endpoint URLs with credentials.
    code = getattr(exc, "response", {}).get("Error", {}).get("Code", "") if exc else ""
    return BackupStoreError(f"S3 {action} failed: {type(exc).__name__} {code}".strip())


def upload(path: str, kind: str, name: str, *, sha256: str, s3=None) -> str:
    s3 = s3 or client()
    target = key(kind, name)
    try:
        s3.upload_file(
            path,
            settings.JEEVES_BACKUP_S3_BUCKET,
            target,
            ExtraArgs={"Metadata": {"sha256": sha256}, "ContentType": "application/octet-stream"},
        )
    except Exception as exc:
        raise _wrap("upload", exc) from exc
    return target


def list_names(kind: str, *, s3=None) -> list[str]:
    s3 = s3 or client()
    prefix = _prefix(kind)
    names: list[str] = []
    try:
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=settings.JEEVES_BACKUP_S3_BUCKET, Prefix=prefix
        ):
            for item in page.get("Contents", []):
                rest = item["Key"][len(prefix) :]
                if "/" not in rest:
                    names.append(rest)
    except Exception as exc:
        raise _wrap("list", exc) from exc
    return names


def prune(kind: str, keep: int, *, s3=None) -> list[str]:
    s3 = s3 or client()
    doomed = to_prune(list_names(kind, s3=s3), keep)
    for name in doomed:
        try:
            s3.delete_object(Bucket=settings.JEEVES_BACKUP_S3_BUCKET, Key=key(kind, name))
        except Exception as exc:
            raise _wrap("delete", exc) from exc
    return doomed


def download(object_key: str, path: str, *, s3=None) -> None:
    s3 = s3 or client()
    try:
        s3.download_file(settings.JEEVES_BACKUP_S3_BUCKET, object_key, path)
    except Exception as exc:
        raise _wrap("download", exc) from exc


def latest_key(*, s3=None) -> str | None:
    """The newest backup across daily and weekly."""
    s3 = s3 or client()
    found = [(name, kind) for kind in KINDS for name in list_names(kind, s3=s3) if name_time(name)]
    if not found:
        return None
    name, kind = max(found)
    return key(kind, name)
