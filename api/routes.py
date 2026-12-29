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

import asyncio
import logging
import mimetypes
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

from app.client_ip import client_ip
from app.state import TEMP_PREFIX, UPLOAD_DIR, s3
from cache.redis import limited, redis_client
from config import (
    ADMIN_ENABLED,
    AWS_S3_BUCKET_NAME,
    BASE_URL,
    DB_BACKEND,
    GLOBAL_RATE_LIMIT_REQUESTS,
    GLOBAL_RATE_LIMIT_WINDOW,
    MAX_FILE_MB,
    MIN_FREE_DISK_MB,
    SITE_NAME,
    STORAGE_BACKEND,
    TELEGRAM_ENABLED,
    WEB_UPLOAD_ENABLED,
)
from db.database import STORAGE_TARGET, Database

router = APIRouter()
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "admin", "templates"))

MIB = 1024 * 1024
CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming chunks

IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "avif"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "ogv"}
AUDIO_EXTS = {"mp3", "wav", "ogg", "m4a", "flac", "aac", "opus"}
PDF_EXTS = {"pdf"}


def safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name or "").strip()
    return cleaned if cleaned.strip(".") else ""


def format_bytes(num: Optional[int]) -> str:
    size = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024.0
    return "0 B"


def get_public_base(request: Request) -> str:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    host = forwarded_host or request.headers.get("host")
    if host:
        scheme = forwarded_proto or request.url.scheme or "http"
        return f"{scheme}://{host}".rstrip("/")
    return BASE_URL


def detect_preview_kind(filename: str) -> tuple[str, str]:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    mime, _ = mimetypes.guess_type(filename)
    mime = mime or "application/octet-stream"
    if ext in IMAGE_EXTS:
        return "image", mime
    if ext in VIDEO_EXTS:
        return "video", mime
    if ext in AUDIO_EXTS:
        return "audio", mime
    if ext in PDF_EXTS:
        return "pdf", mime
    return "none", mime


def serialize_file(row: dict, base_url: str) -> dict:
    expires_at = row.get("expires_at")
    created_at = row.get("created_at")
    file_id = row["file_id"]
    return {
        "file_id": file_id,
        "name": row["name"],
        "file_size": int(row.get("file_size") or 0),
        "size_human": format_bytes(row.get("file_size")),
        "downloads": int(row.get("downloads") or 0),
        "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        "download_url": f"{base_url}/file/{file_id}",
        "share_url": f"{base_url}/f/{file_id}",
    }


async def count_download(ip: str, file_id: str):
    try:
        if await redis_client.set(f"downloaded:{ip}:{file_id}", 1, nx=True, ex=3600):
            await Database.pool.execute(
                "UPDATE files SET downloads = downloads + 1 WHERE file_id=$1 AND storage_target=$2",
                file_id,
                STORAGE_TARGET,
            )
    except Exception:
        logging.exception("Download statistics unavailable")


@router.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    stats = await Database.pool.fetchrow(
        """
        SELECT
          COUNT(*) AS total_files,
          COALESCE(SUM(downloads), 0) AS total_downloads,
          COALESCE(SUM(file_size), 0) AS used_bytes,
          COUNT(*) FILTER (
            WHERE expires_at IS NULL OR expires_at > NOW()
          ) AS active_files
        FROM files WHERE storage_target=$1
        """,
        STORAGE_TARGET,
    )
    recent_rows = await Database.pool.fetch(
        """
        SELECT file_id, name, file_size, downloads, expires_at, created_at
        FROM files
        WHERE storage_target=$1 AND (expires_at IS NULL OR expires_at > NOW())
        ORDER BY created_at DESC
        LIMIT 12
        """,
        STORAGE_TARGET,
    )
    base_url = get_public_base(request)
    recent_files = [serialize_file(dict(r), base_url) for r in recent_rows]

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "request": request,
            "site_name": SITE_NAME,
            "stats": stats,
            "used_human": format_bytes(stats["used_bytes"] if stats else 0),
            "recent_files": recent_files,
            "max_file_mb": MAX_FILE_MB,
            "web_upload_enabled": WEB_UPLOAD_ENABLED,
            "telegram_enabled": TELEGRAM_ENABLED,
            "admin_enabled": ADMIN_ENABLED,
            "storage_backend": STORAGE_BACKEND,
            "db_backend": DB_BACKEND,
        },
    )


@router.get("/f/{file_id}", response_class=HTMLResponse)
async def share_page(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, expires_at, created_at, storage_target
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "File not found")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "This file is offline. Ask the sender to upload it again.")

    base_url = get_public_base(request)
    preview_kind, mime_type = detect_preview_kind(row["name"])
    ext = row["name"].rsplit(".", 1)[-1].upper() if "." in row["name"] else "FILE"
    if len(ext) > 5:
        ext = "FILE"

    return templates.TemplateResponse(
        request,
        "share.html",
        {
            "request": request,
            "site_name": SITE_NAME,
            "file": dict(row),
            "ext": ext,
            "size_human": format_bytes(row["file_size"]),
            "preview_kind": preview_kind,
            "mime_type": mime_type,
            "download_url": f"{base_url}/file/{file_id}",
            "inline_url": f"{base_url}/file/{file_id}?inline=1",
            "share_url": f"{base_url}/f/{file_id}",
            "admin_enabled": ADMIN_ENABLED,
        },
    )


@router.post("/api/upload")
async def upload_file_web(
    request: Request,
    file: UploadFile = File(...),
    ttl: int = Form(0),
):
    if not WEB_UPLOAD_ENABLED:
        raise HTTPException(403, "Web uploads are disabled on this server.")

    ip = client_ip(request)
    if await limited(f"rate:upload:{ip}", max(10, GLOBAL_RATE_LIMIT_REQUESTS // 2), GLOBAL_RATE_LIMIT_WINDOW):
        raise HTTPException(429, "Too many upload requests. Please try again shortly.")

    if ttl < 0 or ttl > 365 * 86400:
        raise HTTPException(400, "Invalid TTL value.")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(UPLOAD_DIR).free
    if free_bytes < MIN_FREE_DISK_MB * MIB:
        raise HTTPException(507, "Server storage is low. Please try again later.")

    file_id = uuid.uuid4().hex
    original_name = safe_filename(file.filename or "") or f"{file_id}.bin"
    max_bytes = MAX_FILE_MB * MIB if MAX_FILE_MB is not None else None

    key = uuid.uuid4().hex
    stored_path = str(UPLOAD_DIR / key) if STORAGE_BACKEND == "local" else key
    total_size = 0

    with TemporaryDirectory(dir=UPLOAD_DIR, prefix=TEMP_PREFIX) as tmpdir:
        temp_path = Path(tmpdir) / "payload"
        try:
            with open(temp_path, "wb") as out:
                while True:
                    chunk = await file.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if max_bytes is not None and total_size > max_bytes:
                        raise HTTPException(
                            413,
                            f"File exceeds maximum allowed size of {MAX_FILE_MB} MB.",
                        )
                    await asyncio.to_thread(out.write, chunk)
        finally:
            await file.close()

        if total_size <= 0:
            raise HTTPException(400, "Cannot upload an empty file.")

        if STORAGE_BACKEND == "local":
            await asyncio.to_thread(os.replace, temp_path, stored_path)
        else:
            await asyncio.to_thread(s3.upload_file, str(temp_path), AWS_S3_BUCKET_NAME, key)

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
    created_at = datetime.now(timezone.utc)

    try:
        await Database.pool.execute(
            """
            INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            file_id,
            stored_path,
            STORAGE_BACKEND,
            STORAGE_TARGET,
            original_name,
            total_size,
            expires_at,
            created_at,
        )
    except Exception:
        if STORAGE_BACKEND == "local":
            Path(stored_path).unlink(missing_ok=True)
        raise

    base_url = get_public_base(request)
    payload = {
        "file_id": file_id,
        "name": original_name,
        "file_size": total_size,
        "size_human": format_bytes(total_size),
        "downloads": 0,
        "ttl": ttl,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "created_at": created_at.isoformat(),
        "download_url": f"{base_url}/file/{file_id}",
        "share_url": f"{base_url}/f/{file_id}",
    }
    return JSONResponse(payload, status_code=201)


@router.get("/api/files")
async def list_recent_files(request: Request, limit: int = Query(20, ge=1, le=50)):
    rows = await Database.pool.fetch(
        """
        SELECT file_id, name, file_size, downloads, expires_at, created_at
        FROM files
        WHERE storage_target=$1 AND (expires_at IS NULL OR expires_at > NOW())
        ORDER BY created_at DESC
        LIMIT $2
        """,
        STORAGE_TARGET,
        limit,
    )
    base_url = get_public_base(request)
    return {"files": [serialize_file(dict(r), base_url) for r in rows]}


@router.get("/api/files/{file_id}")
async def get_file_metadata(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, expires_at, created_at, storage_target
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "File not found")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "This file is offline.")
    return serialize_file(dict(row), get_public_base(request))


@router.get("/file/{file_id}")
async def get_file(file_id: str, request: Request, inline: bool = Query(False)):
    ip = client_ip(request)
    if await limited(f"rate:global:{ip}", GLOBAL_RATE_LIMIT_REQUESTS, GLOBAL_RATE_LIMIT_WINDOW):
        raise HTTPException(429, "Rate limited", headers={"Retry-After": str(GLOBAL_RATE_LIMIT_WINDOW)})

    row = await Database.pool.fetchrow(
        """SELECT path, name, storage_target FROM files
           WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())""",
        file_id,
    )
    if not row:
        raise HTTPException(404, "File not found")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "This file is offline. Ask the sender to upload it again and share a new link.")

    headers = {"Cache-Control": "private, no-store"}
    counter = BackgroundTask(count_download, ip, file_id)
    _, guessed_mime = detect_preview_kind(row["name"])

    if STORAGE_BACKEND == "local":
        if not await asyncio.to_thread(Path(row["path"]).is_file):
            raise HTTPException(404, "File missing")
        disposition = "inline" if inline else "attachment"
        media_type = guessed_mime if inline else "application/octet-stream"
        headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''" + quote(row["name"], safe="")
        response = FileResponse(
            row["path"],
            media_type=media_type,
            headers=headers,
        )
        response.background = counter
        return response

    return await bucket_response(row, request, headers, counter, inline=inline, mime_type=guessed_mime)


class BucketResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.body_stream.close()


async def bucket_response(row, request, headers, counter, inline: bool = False, mime_type: str = "application/octet-stream"):
    from botocore.exceptions import BotoCoreError, ClientError

    params = {"Bucket": AWS_S3_BUCKET_NAME, "Key": row["path"]}
    requested = request.headers.get("range", "")
    if not request.headers.get("if-range") and re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", requested):
        params["Range"] = requested
    try:
        obj = await asyncio.to_thread(s3.get_object, **params)
    except ClientError as exc:
        status = exc.response["ResponseMetadata"]["HTTPStatusCode"]
        if status == 404:
            raise HTTPException(404, "File missing") from exc
        if status == 416:
            raise HTTPException(416, "Range not satisfiable") from exc
        raise HTTPException(503, "Storage unavailable") from exc
    except BotoCoreError as exc:
        raise HTTPException(503, "Storage unavailable") from exc

    disposition = "inline" if inline else "attachment"
    headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''" + quote(row["name"], safe="")
    headers["Accept-Ranges"] = "bytes"
    headers["Content-Length"] = str(obj["ContentLength"])
    if "ContentRange" in obj:
        headers["Content-Range"] = obj["ContentRange"]
    response = BucketResponse(
        obj["Body"].iter_chunks(chunk_size=256 * 1024),
        media_type=mime_type if inline else "application/octet-stream",
        headers=headers,
        status_code=206 if "ContentRange" in obj else 200,
        background=counter,
    )
    response.body_stream = obj["Body"]
    return response
