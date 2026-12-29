# Copyright 2025 Aman
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Optional

from admin.settings_store import get_setting
from app.tg_storage import tg_drive
from cache.redis import redis_client
from config import (
    AWS_DEFAULT_REGION,
    AWS_ENDPOINT_URL,
    AWS_S3_ADDRESSING_STYLE,
    AWS_S3_BUCKET_NAME,
    STORAGE_BACKEND,
)
from db.database import STORAGE_TARGET, Database

log = logging.getLogger(__name__)
TEMP_PREFIX = ".filelink-"
UPLOAD_DIR = Path("uploads").resolve()
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

s3 = None
if STORAGE_BACKEND == "s3":
    import boto3
    from botocore.config import Config

    s3 = boto3.client(
        "s3",
        endpoint_url=AWS_ENDPOINT_URL,
        region_name=AWS_DEFAULT_REGION,
        config=Config(s3={"addressing_style": AWS_S3_ADDRESSING_STYLE}),
    )


def remove_object(path: str, multipart_id: Optional[str] = None, backend: Optional[str] = None):
    effective = backend or STORAGE_BACKEND
    if effective == "telegram":
        return
    if effective == "local":
        target = Path(path)
        if target.parent.resolve() != UPLOAD_DIR:
            raise ValueError("Unexpected local storage path")
        target.unlink(missing_ok=True)
    else:
        from botocore.exceptions import ClientError

        if not re.fullmatch(r"(?:(?:[0-9]+|u-[0-9a-fA-F]{32})/[0-9a-fA-F]{32}|[^/\\]+)", path) or path in {".", ".."}:
            raise ValueError("Unexpected bucket key")
        if multipart_id and s3 is not None:
            try:
                s3.abort_multipart_upload(Bucket=AWS_S3_BUCKET_NAME, Key=path, UploadId=multipart_id)
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "NoSuchUpload":
                    raise
        if s3 is not None:
            s3.delete_object(Bucket=AWS_S3_BUCKET_NAME, Key=path)


async def purge(file_id: str, path: str, backend: Optional[str] = None):
    effective = backend or STORAGE_BACKEND
    if effective == "telegram":
        await tg_drive.delete_manifest(path)
    else:
        await asyncio.to_thread(remove_object, path, None, effective)

    await Database.pool.execute(
        "DELETE FROM files WHERE file_id=$1 AND expires_at <= NOW()",
        file_id,
    )
    try:
        await redis_client.delete(f"file:{file_id}")
    except Exception:
        log.warning("Could not clear obsolete file cache for %s", file_id)


async def cleanup_once():
    enabled = await get_setting("cleanup_enabled", "true") == "true"
    rows = await Database.pool.fetch(
        """SELECT file_id, path, backend FROM files
           WHERE expires_at IS NOT NULL AND expires_at <= NOW() AND ($1 OR delete_pending)""",
        enabled,
    )
    for row in rows:
        try:
            await purge(row["file_id"], row["path"], row.get("backend"))
        except Exception:
            log.exception("Will retry deletion of %s", row["file_id"])


def clean_temp_files():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 86400
    for folder in UPLOAD_DIR.glob(f"{TEMP_PREFIX}*"):
        try:
            if folder.is_symlink() or not folder.is_dir() or folder.stat().st_mtime >= cutoff:
                continue
            files = list(folder.iterdir())
            if any(
                f.name not in {"payload", "payload.temp"} or f.stat().st_mtime >= cutoff
                for f in files
            ):
                continue
            for f in files:
                f.unlink(missing_ok=True)
            folder.rmdir()
        except OSError:
            log.exception("Could not clean temporary upload directory")


async def discard_pending(file_id: str) -> bool:
    async with Database.pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "DELETE FROM pending_uploads WHERE file_id=$1 AND storage_target=$2 RETURNING path, multipart_id, backend",
            file_id,
            STORAGE_TARGET,
        )
        if row is None:
            return False
        await asyncio.to_thread(remove_object, row["path"], row["multipart_id"], row.get("backend"))
        return True


async def recover_uploads():
    await asyncio.to_thread(clean_temp_files)
    rows = await Database.pool.fetch(
        """SELECT file_id FROM pending_uploads
           WHERE storage_target=$1 AND started_at < NOW() - INTERVAL '1 day'""",
        STORAGE_TARGET,
    )
    for row in rows:
        try:
            await discard_pending(row["file_id"])
        except Exception:
            log.exception("Could not recover interrupted upload %s", row["file_id"])


async def cleanup_expired_files():
    next_recovery = 0.0
    while True:
        try:
            await cleanup_once()
            if time.monotonic() >= next_recovery:
                await recover_uploads()
                next_recovery = time.monotonic() + 3600
        except Exception:
            log.exception("Cleanup failed")
        await asyncio.sleep(30)
