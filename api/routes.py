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
import json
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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

from app.client_ip import client_ip
from app.state import TEMP_PREFIX, UPLOAD_DIR, purge, s3
from app.tg_storage import CLIENT_CHUNK_SIZE, TelegramAuthError, tg_drive
from cache.redis import limited, redis_client
from config import (
    ADMIN_ENABLED,
    API_HASH,
    API_ID,
    AWS_S3_BUCKET_NAME,
    BASE_URL,
    DB_BACKEND,
    GLOBAL_RATE_LIMIT_REQUESTS,
    GLOBAL_RATE_LIMIT_WINDOW,
    MAX_FILE_MB,
    MIN_FREE_DISK_MB,
    REQUIRE_TG_LOGIN,
    SITE_NAME,
    STORAGE_BACKEND,
    WEB_UPLOAD_ENABLED,
)
from db.database import STORAGE_TARGET, Database

router = APIRouter()
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "admin", "templates"))

MIB = 1024 * 1024
STREAM_CHUNK_SIZE = 1024 * 1024
MAX_S3_PARTS = 9500

IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "avif"}
VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "ogv"}
AUDIO_EXTS = {"mp3", "wav", "ogg", "m4a", "flac", "aac", "opus"}
PDF_EXTS = {"pdf"}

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
        "backend": row.get("backend") or STORAGE_BACKEND,
        "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        "download_url": f"{base_url}/file/{file_id}",
        "share_url": f"{base_url}/f/{file_id}",
    }


def _compute_chunk_size(total_size: int, backend: str) -> int:
    if backend == "telegram":
        return CLIENT_CHUNK_SIZE  # 8 MiB exact multiple of 512 KiB MTProto part size
    if total_size <= 0:
        return CLIENT_CHUNK_SIZE
    needed = math.ceil(total_size / MAX_S3_PARTS)
    if needed <= CLIENT_CHUNK_SIZE:
        return CLIENT_CHUNK_SIZE
    return int(math.ceil(needed / MIB) * MIB)


async def _get_logged_in_tg_account(request: Request) -> Optional[dict[str, Any]]:
    sess_id = request.session.get("tg_account_id")
    if sess_id:
        acc = await tg_drive.get_account_row(int(sess_id))
        if acc:
            return acc
        request.session.pop("tg_account_id", None)
    return None


async def _abort_session(session: dict[str, Any]):
    try:
        if session["backend"] == "local":
            Path(session["temp_path"]).unlink(missing_ok=True)
        elif session["backend"] == "s3" and session.get("multipart_id") and s3 is not None:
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
                "UPDATE files SET downloads = downloads + 1 WHERE file_id=$1",
                file_id,
            )
    except Exception:
        logging.exception("Download statistics unavailable")


# ============================================================
# Pages: Home, Telegram Login, File Share
# ============================================================


@router.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    can_upload = WEB_UPLOAD_ENABLED and bool(tg_account)

    stats = None
    recent_files = []
    if tg_account:
        owner_id = int(tg_account["id"])
        stats = await Database.pool.fetchrow(
            """
            SELECT
              COUNT(*) AS total_files,
              COALESCE(SUM(downloads), 0) AS total_downloads,
              COALESCE(SUM(file_size), 0) AS used_bytes,
              COUNT(*) FILTER (
                WHERE expires_at IS NULL OR expires_at > NOW()
              ) AS active_files
            FROM files
            WHERE owner_account_id=$1
            """,
            owner_id,
        )
        recent_rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, expires_at, created_at
            FROM files
            WHERE owner_account_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC
            LIMIT 30
            """,
            owner_id,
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
            "can_upload": can_upload,
            "tg_account": tg_account,
            "is_admin": is_admin,
            "has_env_api": bool(API_ID and API_HASH),
            "admin_enabled": ADMIN_ENABLED,
            "storage_backend": STORAGE_BACKEND,
            "db_backend": DB_BACKEND,
        },
    )


@router.get("/login", response_class=HTMLResponse)
async def tg_login_page(request: Request):
    tg_account = await _get_logged_in_tg_account(request)
    if tg_account:
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        request,
        "tg_login.html",
        {
            "request": request,
            "site_name": SITE_NAME,
            "is_admin": bool(request.session.get("admin_id")),
            "has_env_api": bool(API_ID and API_HASH),
            "default_api_id": API_ID or "",
        },
    )


@router.get("/f/{file_id}", response_class=HTMLResponse)
async def share_page(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, backend, expires_at, created_at
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp hoặc liên kết đã hết hạn.")

    base_url = get_public_base(request)
    preview_kind, mime_type = detect_preview_kind(row["name"])
    ext = row["name"].rsplit(".", 1)[-1].upper() if "." in row["name"] else "TỆP"
    if len(ext) > 5:
        ext = "TỆP"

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
# Telegram Account Auth & Cloud Management APIs
# ============================================================


@router.post("/api/tg/auth/send-code")
async def tg_auth_send_code(request: Request, payload: dict[str, Any] = Body(...)):
    phone = str(payload.get("phone") or "").strip()
    raw_api_id = str(payload.get("api_id") or "").strip()
    raw_api_hash = str(payload.get("api_hash") or "").strip()

    api_id = int(raw_api_id) if raw_api_id.isdigit() else API_ID
    api_hash = raw_api_hash or API_HASH

    if not api_id or not api_hash:
        raise HTTPException(
            400,
            "Cần nhập API_ID và API_HASH lấy miễn phí từ https://my.telegram.org.",
        )

    try:
        token = await tg_drive.send_login_code(api_id, api_hash, phone)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    return {"ok": True, "login_token": token}


@router.post("/api/tg/auth/verify-code")
async def tg_auth_verify_code(request: Request, payload: dict[str, Any] = Body(...)):
    token = str(payload.get("login_token") or "").strip()
    code = str(payload.get("code") or "").strip()
    try:
        acc = await tg_drive.verify_login_code(token, code)
    except TelegramAuthError as exc:
        if exc.need_2fa:
            return JSONResponse(
                {"ok": False, "need_2fa": True, "detail": exc.message},
                status_code=200,
            )
        raise HTTPException(exc.status_code, exc.message) from exc

    request.session["tg_account_id"] = int(acc["id"])
    return {
        "ok": True,
        "account": {
            "id": acc["id"],
            "first_name": acc["first_name"],
            "username": acc["username"],
            "phone": acc["phone"],
            "storage_chat_title": acc["storage_chat_title"],
        },
    }


@router.post("/api/tg/auth/verify-2fa")
async def tg_auth_verify_2fa(request: Request, payload: dict[str, Any] = Body(...)):
    token = str(payload.get("login_token") or "").strip()
    password = str(payload.get("password") or "")
    try:
        acc = await tg_drive.verify_login_2fa(token, password)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    request.session["tg_account_id"] = int(acc["id"])
    return {
        "ok": True,
        "account": {
            "id": acc["id"],
            "first_name": acc["first_name"],
            "username": acc["username"],
            "phone": acc["phone"],
            "storage_chat_title": acc["storage_chat_title"],
        },
    }


@router.post("/api/tg/logout")
async def tg_auth_logout(request: Request):
    acc = await _get_logged_in_tg_account(request)
    if acc:
        await tg_drive.logout_account(int(acc["id"]))
    request.session.pop("tg_account_id", None)
    return {"ok": True}


@router.get("/api/tg/dialogs")
async def tg_list_dialogs(request: Request):
    acc = await _get_logged_in_tg_account(request)
    if not acc:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram trước.")
    try:
        targets = await tg_drive.list_storage_targets(int(acc["id"]))
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return {
        "current_id": acc["storage_chat_id"],
        "current_title": acc["storage_chat_title"],
        "targets": targets,
    }


@router.post("/api/tg/storage")
async def tg_select_storage(request: Request, payload: dict[str, Any] = Body(...)):
    acc = await _get_logged_in_tg_account(request)
    if not acc:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram trước.")
    chat_id = str(payload.get("chat_id") or "me").strip()
    title = str(payload.get("title") or "Tin nhắn đã lưu (Saved Messages)").strip()
    await tg_drive.set_storage_target(int(acc["id"]), chat_id, title)
    return {"ok": True, "chat_id": chat_id, "title": title}


@router.get("/api/tg/messages")
async def tg_list_messages(request: Request, limit: int = Query(30, ge=1, le=80)):
    acc = await _get_logged_in_tg_account(request)
    if not acc:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram trước.")
    try:
        items = await tg_drive.list_telegram_files(int(acc["id"]), limit=limit)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    for item in items:
        item["size_human"] = format_bytes(item["size"])
    return {
        "storage_title": acc["storage_chat_title"],
        "files": items,
    }


@router.post("/api/tg/import")
async def tg_import_existing_message(request: Request, payload: dict[str, Any] = Body(...)):
    acc = await _get_logged_in_tg_account(request)
    if not acc:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram trước.")

    try:
        message_id = int(payload.get("message_id"))
        size = int(payload.get("size") or 0)
        ttl = int(payload.get("ttl") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Thông tin tin nhắn Telegram không hợp lệ.")

    name = safe_filename(str(payload.get("name") or "")) or f"telegram_{message_id}.bin"
    chat_id = str(payload.get("chat_id") or acc.get("storage_chat_id") or "me")
    if size <= 0:
        raise HTTPException(400, "Không xác định được dung lượng tệp.")

    file_id = uuid.uuid4().hex
    manifest = {
        "account_id": int(acc["id"]),
        "volumes": [{"chat_id": chat_id, "message_id": message_id, "size": size}],
    }
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
    created_at = datetime.now(timezone.utc)

    await Database.pool.execute(
        """
        INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at, owner_account_id)
        VALUES ($1, $2, 'telegram', 'telegram:mtproto', $3, $4, $5, $6, $7)
        """,
        file_id,
        json.dumps(manifest),
        name,
        size,
        expires_at,
        created_at,
        int(acc["id"]),
    )

    base_url = get_public_base(request)
    return JSONResponse(
        {
            "file_id": file_id,
            "name": name,
            "file_size": size,
            "size_human": format_bytes(size),
            "downloads": 0,
            "backend": "telegram",
            "expires_at": expires_at.isoformat() if expires_at else None,
            "created_at": created_at.isoformat(),
            "download_url": f"{base_url}/file/{file_id}",
            "share_url": f"{base_url}/f/{file_id}",
        },
        status_code=201,
    )


# ============================================================
# Chunked Upload API (Direct to Telegram Cloud / S3 / Local)
# ============================================================


@router.post("/api/upload/init")
async def init_chunked_upload(request: Request, payload: dict[str, Any] = Body(...)):
    if not WEB_UPLOAD_ENABLED:
        raise HTTPException(403, "Tính năng tải lên qua web hiện đang bị tắt.")

    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))

    # If user is logged in to Telegram, always store directly to Telegram Cloud!
    effective_backend = "telegram" if tg_account else STORAGE_BACKEND
    if effective_backend == "telegram" and not tg_account:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram để tải tệp lên kho lưu trữ Telegram.")
    if REQUIRE_TG_LOGIN and not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản trước khi tải tệp lên.")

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
    chunk_size = _compute_chunk_size(total_size, effective_backend)

    session: dict[str, Any] = {
        "upload_id": upload_id,
        "file_id": file_id,
        "name": filename,
        "expected_size": total_size,
        "received_bytes": 0,
        "ttl": ttl,
        "backend": effective_backend,
        "owner_account_id": int(tg_account["id"]) if tg_account else None,
        "chunk_size": chunk_size,
        "parts": {},
        "lock": asyncio.Lock(),
        "updated_at": time.monotonic(),
    }

    if effective_backend == "telegram":
        try:
            uploader = await tg_drive.create_volume_uploader(
                int(tg_account["id"]), filename, total_size
            )
        except TelegramAuthError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc
        session["tg_uploader"] = uploader
        session["stored_path"] = "telegram"
    elif effective_backend == "local":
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
        "backend": effective_backend,
        "owner_account_id": int(tg_account["id"]) if tg_account else None,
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
        if session["backend"] == "telegram":
            if part_number in session["parts"]:
                return {
                    "ok": True,
                    "part_number": part_number,
                    "received_bytes": session["received_bytes"],
                }
            try:
                await session["tg_uploader"].feed_chunk(data)
            except Exception as exc:
                logging.exception("Telegram chunk upload failed")
                raise HTTPException(502, f"Lỗi khi đẩy phân mảnh lên Telegram: {exc}") from exc
            session["parts"][part_number] = len(data)
            session["received_bytes"] += len(data)
        elif session["backend"] == "local":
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

        backend = session["backend"]
        if backend == "telegram":
            try:
                manifest = await session["tg_uploader"].finalize()
            except Exception as exc:
                logging.exception("Failed finalizing Telegram upload")
                raise HTTPException(502, f"Không thể hoàn tất lưu tệp lên Telegram: {exc}") from exc
            stored_path = json.dumps(manifest)
            total_size = session["received_bytes"]
            target_id = "telegram:mtproto"
        elif backend == "local":
            temp_path = Path(session["temp_path"])
            if not temp_path.is_file():
                raise HTTPException(404, "Không tìm thấy tệp tạm trên máy chủ.")
            total_size = temp_path.stat().st_size
            await asyncio.to_thread(os.replace, temp_path, session["stored_path"])
            stored_path = session["stored_path"]
            target_id = STORAGE_TARGET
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
            stored_path = session["stored_path"]
            total_size = session["received_bytes"]
            target_id = STORAGE_TARGET

        ttl = session["ttl"]
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
        created_at = datetime.now(timezone.utc)

        try:
            await Database.pool.execute(
                """
                INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at, owner_account_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                session["file_id"],
                stored_path,
                backend,
                target_id,
                session["name"],
                total_size,
                expires_at,
                created_at,
                session.get("owner_account_id"),
            )
        except Exception:
            if backend == "local":
                Path(stored_path).unlink(missing_ok=True)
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
            "backend": backend,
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

    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if REQUIRE_TG_LOGIN and not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram trước khi tải lên.")

    ip = client_ip(request)
    if await limited(f"rate:upload:{ip}", max(20, GLOBAL_RATE_LIMIT_REQUESTS // 2), GLOBAL_RATE_LIMIT_WINDOW):
        raise HTTPException(429, "Quá nhiều yêu cầu tải lên. Vui lòng thử lại sau ít giây.")

    if ttl < 0 or ttl > 365 * 86400:
        raise HTTPException(400, "Thời gian hết hạn (TTL) không hợp lệ.")

    file_id = uuid.uuid4().hex
    original_name = safe_filename(file.filename or "") or f"{file_id}.bin"
    max_bytes = MAX_FILE_MB * MIB if MAX_FILE_MB is not None else None
    key = uuid.uuid4().hex
    total_size = 0

    if tg_account:
        # Read into chunks and stream directly via TelegramVolumeUploadState
        data = await file.read()
        await file.close()
        total_size = len(data)
        if total_size <= 0:
            raise HTTPException(400, "Không thể tải lên tệp rỗng.")
        uploader = await tg_drive.create_volume_uploader(int(tg_account["id"]), original_name, total_size)
        await uploader.feed_chunk(data)
        manifest = await uploader.finalize()
        stored_path = json.dumps(manifest)
        backend = "telegram"
        target_id = "telegram:mtproto"
    else:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        stored_path = str(UPLOAD_DIR / key) if STORAGE_BACKEND == "local" else key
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
                            raise HTTPException(413, f"Tệp vượt quá giới hạn cho phép ({MAX_FILE_MB} MB).")
                        await asyncio.to_thread(out.write, chunk)
            finally:
                await file.close()
            if total_size <= 0:
                raise HTTPException(400, "Không thể tải lên tệp rỗng.")
            if STORAGE_BACKEND == "local":
                await asyncio.to_thread(os.replace, temp_path, stored_path)
            else:
                await asyncio.to_thread(s3.upload_file, str(temp_path), AWS_S3_BUCKET_NAME, key)
        backend = STORAGE_BACKEND
        target_id = STORAGE_TARGET

    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
    created_at = datetime.now(timezone.utc)

    await Database.pool.execute(
        """
        INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at, owner_account_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        """,
        file_id,
        stored_path,
        backend,
        target_id,
        original_name,
        total_size,
        expires_at,
        created_at,
        int(tg_account["id"]) if tg_account else None,
    )

    base_url = get_public_base(request)
    return JSONResponse(
        {
            "file_id": file_id,
            "name": original_name,
            "file_size": total_size,
            "size_human": format_bytes(total_size),
            "downloads": 0,
            "backend": backend,
            "ttl": ttl,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "created_at": created_at.isoformat(),
            "download_url": f"{base_url}/file/{file_id}",
            "share_url": f"{base_url}/f/{file_id}",
        },
        status_code=201,
    )


@router.get("/api/files")
async def list_recent_files(request: Request, limit: int = Query(20, ge=1, le=50)):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        return {"files": []}
    if tg_account and not is_admin:
        rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, expires_at, created_at
            FROM files
            WHERE owner_account_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC
            LIMIT $2
            """,
            int(tg_account["id"]),
            limit,
        )
    else:
        rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, expires_at, created_at
            FROM files
            WHERE expires_at IS NULL OR expires_at > NOW()
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    base_url = get_public_base(request)
    return {"files": [serialize_file(dict(r), base_url) for r in rows]}


@router.delete("/api/files/{file_id}")
async def delete_own_file(file_id: str, request: Request):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập để xóa tệp.")

    row = await Database.pool.fetchrow(
        "SELECT file_id, path, backend, owner_account_id FROM files WHERE file_id=$1",
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")

    if not is_admin and row.get("owner_account_id") != int(tg_account["id"]):
        raise HTTPException(403, "Bạn không có quyền xóa tệp của tài khoản khác.")

    await Database.pool.execute(
        "UPDATE files SET expires_at=NOW(), delete_pending=TRUE WHERE file_id=$1",
        file_id,
    )
    await purge(file_id, row["path"], row.get("backend"))
    return {"ok": True, "file_id": file_id}


@router.get("/api/files/{file_id}")
async def get_file_metadata(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, backend, expires_at, created_at
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")
    return serialize_file(dict(row), get_public_base(request))


# ============================================================
# Direct Download / Stream Endpoint (Public, supports HTTP 206)
# ============================================================


def _parse_single_range(range_header: str, file_size: int) -> Optional[tuple[int, int]]:
    if not range_header:
        return None
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        suffix = int(end_s)
        if suffix <= 0:
            raise HTTPException(416, "Phạm vi byte không hợp lệ.")
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s != "" else file_size - 1
    if start >= file_size or start > end:
        raise HTTPException(
            416,
            "Phạm vi byte vượt quá kích thước tệp.",
            headers={"Content-Range": f"bytes */{file_size}"},
        )
    return start, min(end, file_size - 1)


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
        """SELECT path, name, file_size, backend FROM files
           WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())""",
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")

    headers = {"Cache-Control": "private, no-store"}
    counter = BackgroundTask(count_download, ip, file_id)
    _, guessed_mime = detect_preview_kind(row["name"])
    backend = row.get("backend") or STORAGE_BACKEND

    if backend == "telegram":
        try:
            manifest = json.loads(row["path"])
        except Exception as exc:
            raise HTTPException(500, "Dữ liệu tệp Telegram bị hỏng.") from exc

        total_size = int(row["file_size"] or sum(int(v["size"]) for v in manifest.get("volumes", [])))
        if total_size <= 0:
            raise HTTPException(404, "Tệp rỗng hoặc không tồn tại.")

        byte_range = _parse_single_range(request.headers.get("range", ""), total_size)
        if byte_range is not None:
            start, end = byte_range
            status_code = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
        else:
            start, end = 0, total_size - 1
            status_code = 200

        disposition = "inline" if inline else "attachment"
        headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''" + quote(row["name"], safe="")
        headers["Accept-Ranges"] = "bytes"
        headers["Content-Length"] = str(end - start + 1)

        return StreamingResponse(
            tg_drive.stream_manifest(manifest, start, end),
            status_code=status_code,
            media_type=guessed_mime if inline else "application/octet-stream",
            headers=headers,
            background=counter,
        )

    if backend == "local":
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

    if s3 is None:
        raise HTTPException(503, "Kho lưu trữ S3/R2 chưa được cấu hình.")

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
