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
import math
import mimetypes
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Request, UploadFile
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
STREAM_CHUNK_SIZE = 1024 * 1024  # 1 MiB
DEFAULT_CLIENT_CHUNK_SIZE = 8 * MIB  # 8 MiB per chunk (safe for Cloudflare/Render & S3 >= 5 MiB)
MAX_S3_PARTS = 9500

IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "avif"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "ogv"}
AUDIO_EXTS = {"mp3", "wav", "ogg", "m4a", "flac", "aac", "opus"}
PDF_EXTS = {"pdf"}

# Active chunked upload sessions (single-worker FastAPI)
_UPLOAD_SESSIONS: dict[str, dict[str, Any]] = {}
_SESSION_LOCK = asyncio.Lock()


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


def _compute_chunk_size(total_size: int) -> int:
    if total_size <= 0:
        return DEFAULT_CLIENT_CHUNK_SIZE
    needed = math.ceil(total_size / MAX_S3_PARTS)
    if needed <= DEFAULT_CLIENT_CHUNK_SIZE:
        return DEFAULT_CLIENT_CHUNK_SIZE
    # Round up to whole MiB
    return int(math.ceil(needed / MIB) * MIB)


async def _abort_session(session: dict[str, Any]):
    try:
        if session["backend"] == "local":
            Path(session["temp_path"]).unlink(missing_ok=True)
        elif session.get("multipart_id") and s3 is not None:
            await asyncio.to_thread(
                s3.abort_multipart_upload,
                Bucket=AWS_S3_BUCKET_NAME,
                Key=session["stored_path"],
                UploadId=session["multipart_id"],
            )
    except Exception:
        logging.exception("Failed to clean aborted upload session")


async def _prune_stale_sessions():
    cutoff = time.monotonic() - 24 * 3600
    stale_ids = [sid for sid, s in _UPLOAD_SESSIONS.items() if s.get("updated_at", 0) < cutoff]
    for sid in stale_ids:
        sess = _UPLOAD_SESSIONS.pop(sid, None)
        if sess:
            await _abort_session(sess)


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
        raise HTTPException(404, "Không tìm thấy tệp hoặc liên kết đã hết hạn.")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "Tệp này đang ngoại tuyến. Vui lòng tải lên lại và chia sẻ liên kết mới.")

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


# ============================================================
# Chunked Upload API (Unlimited file size, streaming to disk/S3)
# ============================================================


@router.post("/api/upload/init")
async def init_chunked_upload(request: Request, payload: dict[str, Any] = Body(...)):
    if not WEB_UPLOAD_ENABLED:
        raise HTTPException(403, "Tính năng tải lên qua web hiện đang bị tắt.")

    filename = safe_filename(str(payload.get("filename") or ""))
    try:
        total_size = int(payload.get("size") or 0)
        ttl = int(payload.get("ttl") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Tham số dung lượng hoặc thời hạn không hợp lệ.")

    if total_size <= 0:
        raise HTTPException(400, "Không thể tải lên tệp rỗng (0 byte).")
    if ttl < 0 or ttl > 365 * 86400:
        raise HTTPException(400, "Thời gian hết hạn (TTL) không hợp lệ.")
    if MAX_FILE_MB is not None and total_size > MAX_FILE_MB * MIB:
        raise HTTPException(413, f"Tệp vượt quá giới hạn cho phép ({MAX_FILE_MB} MB).")

    file_id = uuid.uuid4().hex
    if not filename:
        filename = f"{file_id}.bin"

    upload_id = uuid.uuid4().hex
    key = uuid.uuid4().hex
    chunk_size = _compute_chunk_size(total_size)

    session: dict[str, Any] = {
        "upload_id": upload_id,
        "file_id": file_id,
        "name": filename,
        "expected_size": total_size,
        "received_bytes": 0,
        "ttl": ttl,
        "backend": STORAGE_BACKEND,
        "chunk_size": chunk_size,
        "parts": {},
        "lock": asyncio.Lock(),
        "updated_at": time.monotonic(),
    }

    if STORAGE_BACKEND == "local":
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        if MIN_FREE_DISK_MB > 0:
            free_bytes = shutil.disk_usage(UPLOAD_DIR).free
            if free_bytes < MIN_FREE_DISK_MB * MIB:
                raise HTTPException(507, "Dung lượng ổ đĩa máy chủ đã đầy.")
        temp_path = str(UPLOAD_DIR / f"{TEMP_PREFIX}{upload_id}.part")
        stored_path = str(UPLOAD_DIR / key)
        Path(temp_path).touch()
        session["temp_path"] = temp_path
        session["stored_path"] = stored_path
    else:
        resp = await asyncio.to_thread(
            s3.create_multipart_upload,
            Bucket=AWS_S3_BUCKET_NAME,
            Key=key,
        )
        session["stored_path"] = key
        session["multipart_id"] = resp["UploadId"]

    async with _SESSION_LOCK:
        await _prune_stale_sessions()
        _UPLOAD_SESSIONS[upload_id] = session

    return {
        "upload_id": upload_id,
        "file_id": file_id,
        "chunk_size": chunk_size,
        "total_chunks": max(1, math.ceil(total_size / chunk_size)),
    }


@router.post("/api/upload/chunk/{upload_id}")
async def upload_chunk(
    upload_id: str,
    request: Request,
    part_number: int = Query(..., ge=1),
):
    session = _UPLOAD_SESSIONS.get(upload_id)
    if not session:
        raise HTTPException(404, "Phiên tải lên không tồn tại hoặc đã hết hạn.")

    data = await request.body()
    if not data:
        raise HTTPException(400, "Dữ liệu phân mảnh bị trống.")

    async with session["lock"]:
        session["updated_at"] = time.monotonic()
        if session["backend"] == "local":
            offset = (part_number - 1) * session["chunk_size"]

            def _write_part():
                with open(session["temp_path"], "r+b") as fh:
                    fh.seek(offset)
                    fh.write(data)

            await asyncio.to_thread(_write_part)
            prev_len = session["parts"].get(part_number, 0)
            session["parts"][part_number] = len(data)
            session["received_bytes"] += len(data) - prev_len
        else:
            resp = await asyncio.to_thread(
                s3.upload_part,
                Bucket=AWS_S3_BUCKET_NAME,
                Key=session["stored_path"],
                PartNumber=part_number,
                UploadId=session["multipart_id"],
                Body=data,
            )
            prev = session["parts"].get(part_number)
            prev_len = prev["size"] if prev else 0
            session["parts"][part_number] = {"etag": resp["ETag"], "size": len(data)}
            session["received_bytes"] += len(data) - prev_len

    return {
        "ok": True,
        "part_number": part_number,
        "received_bytes": session["received_bytes"],
    }


@router.post("/api/upload/complete/{upload_id}")
async def complete_chunked_upload(upload_id: str, request: Request):
    session = _UPLOAD_SESSIONS.get(upload_id)
    if not session:
        raise HTTPException(404, "Phiên tải lên không tồn tại hoặc đã hoàn tất.")

    async with session["lock"]:
        if not session["parts"]:
            raise HTTPException(400, "Chưa nhận được dữ liệu tệp.")

        if session["backend"] == "local":
            temp_path = Path(session["temp_path"])
            if not temp_path.is_file():
                raise HTTPException(404, "Không tìm thấy tệp tạm trên máy chủ.")
            total_size = temp_path.stat().st_size
            await asyncio.to_thread(os.replace, temp_path, session["stored_path"])
        else:
            ordered_parts = [
                {"PartNumber": num, "ETag": info["etag"]}
                for num, info in sorted(session["parts"].items())
            ]
            await asyncio.to_thread(
                s3.complete_multipart_upload,
                Bucket=AWS_S3_BUCKET_NAME,
                Key=session["stored_path"],
                UploadId=session["multipart_id"],
                MultipartUpload={"Parts": ordered_parts},
            )
            total_size = session["received_bytes"]

        ttl = session["ttl"]
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
        created_at = datetime.now(timezone.utc)

        try:
            await Database.pool.execute(
                """
                INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                session["file_id"],
                session["stored_path"],
                session["backend"],
                STORAGE_TARGET,
                session["name"],
                total_size,
                expires_at,
                created_at,
            )
        except Exception:
            if session["backend"] == "local":
                Path(session["stored_path"]).unlink(missing_ok=True)
            raise
        finally:
            _UPLOAD_SESSIONS.pop(upload_id, None)

    base_url = get_public_base(request)
    return JSONResponse(
        {
            "file_id": session["file_id"],
            "name": session["name"],
            "file_size": total_size,
            "size_human": format_bytes(total_size),
            "downloads": 0,
            "ttl": ttl,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "created_at": created_at.isoformat(),
            "download_url": f"{base_url}/file/{session['file_id']}",
            "share_url": f"{base_url}/f/{session['file_id']}",
        },
        status_code=201,
    )


@router.delete("/api/upload/{upload_id}")
async def cancel_chunked_upload(upload_id: str):
    session = _UPLOAD_SESSIONS.pop(upload_id, None)
    if session:
        await _abort_session(session)
    return {"ok": True}


# ============================================================
# Standard Single-Request Upload API (for direct API / scripts)
# ============================================================


@router.post("/api/upload")
async def upload_file_web(
    request: Request,
    file: UploadFile = File(...),
    ttl: int = Form(0),
):
    if not WEB_UPLOAD_ENABLED:
        raise HTTPException(403, "Tính năng tải lên qua web hiện đang bị tắt.")

    ip = client_ip(request)
    if await limited(f"rate:upload:{ip}", max(20, GLOBAL_RATE_LIMIT_REQUESTS // 2), GLOBAL_RATE_LIMIT_WINDOW):
        raise HTTPException(429, "Quá nhiều yêu cầu tải lên. Vui lòng thử lại sau ít giây.")

    if ttl < 0 or ttl > 365 * 86400:
        raise HTTPException(400, "Thời gian hết hạn (TTL) không hợp lệ.")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    if MIN_FREE_DISK_MB > 0:
        free_bytes = shutil.disk_usage(UPLOAD_DIR).free
        if free_bytes < MIN_FREE_DISK_MB * MIB:
            raise HTTPException(507, "Dung lượng ổ đĩa máy chủ đã đầy.")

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
                    chunk = await file.read(STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if max_bytes is not None and total_size > max_bytes:
                        raise HTTPException(
                            413,
                            f"Tệp vượt quá giới hạn cho phép ({MAX_FILE_MB} MB).",
                        )
                    await asyncio.to_thread(out.write, chunk)
        finally:
            await file.close()

        if total_size <= 0:
            raise HTTPException(400, "Không thể tải lên tệp rỗng.")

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
        raise HTTPException(404, "Không tìm thấy tệp.")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "Tệp này đang ngoại tuyến.")
    return serialize_file(dict(row), get_public_base(request))


@router.get("/file/{file_id}")
async def get_file(file_id: str, request: Request, inline: bool = Query(False)):
    ip = client_ip(request)
    if await limited(f"rate:global:{ip}", GLOBAL_RATE_LIMIT_REQUESTS, GLOBAL_RATE_LIMIT_WINDOW):
        raise HTTPException(
            429,
            "Bạn gửi yêu cầu quá nhanh. Vui lòng thử lại sau ít giây.",
            headers={"Retry-After": str(GLOBAL_RATE_LIMIT_WINDOW)},
        )

    row = await Database.pool.fetchrow(
        """SELECT path, name, storage_target FROM files
           WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())""",
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")
    if row["storage_target"] != STORAGE_TARGET:
        raise HTTPException(503, "Tệp này đang ngoại tuyến. Vui lòng yêu cầu người gửi tải lên lại.")

    headers = {"Cache-Control": "private, no-store"}
    counter = BackgroundTask(count_download, ip, file_id)
    _, guessed_mime = detect_preview_kind(row["name"])

    if STORAGE_BACKEND == "local":
        if not await asyncio.to_thread(Path(row["path"]).is_file):
            raise HTTPException(404, "Tệp không còn tồn tại trên máy chủ.")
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


async def bucket_response(
    row,
    request,
    headers,
    counter,
    inline: bool = False,
    mime_type: str = "application/octet-stream",
):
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
            raise HTTPException(404, "Tệp không còn tồn tại trên kho lưu trữ.") from exc
        if status == 416:
            raise HTTPException(416, "Phạm vi byte yêu cầu không hợp lệ.") from exc
        raise HTTPException(503, "Kho lưu trữ tạm thời không khả dụng.") from exc
    except BotoCoreError as exc:
        raise HTTPException(503, "Kho lưu trữ tạm thời không khả dụng.") from exc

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
