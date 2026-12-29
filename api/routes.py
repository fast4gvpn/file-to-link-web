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

from admin.settings_store import get_site_config
from app.client_ip import client_ip
from app.remote_sync import detect_url_kind, remote_manager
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
    STORAGE_BACKEND,
    WEB_UPLOAD_ENABLED,
)
from db.database import STORAGE_TARGET, Database, classify_filename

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

CATEGORY_LABELS = {
    "all": "Tất cả",
    "video": "Video",
    "image": "Hình ảnh",
    "audio": "Âm thanh",
    "document": "Tài liệu",
    "archive": "Nén & Cài đặt",
    "other": "Khác",
}

_UPLOAD_SESSIONS: dict[str, dict[str, Any]] = {}
_FINGERPRINT_INDEX: dict[str, str] = {}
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
    name = row["name"]
    category = row.get("category") or classify_filename(name)
    ext = name.rsplit(".", 1)[-1].upper() if "." in name else "TỆP"
    if len(ext) > 4:
        ext = "TỆP"
    return {
        "file_id": file_id,
        "name": name,
        "ext": ext,
        "file_size": int(row.get("file_size") or 0),
        "size_human": format_bytes(row.get("file_size")),
        "downloads": int(row.get("downloads") or 0),
        "backend": row.get("backend") or STORAGE_BACKEND,
        "space": row.get("space") or "user",
        "folder": row.get("folder") or "Mặc định",
        "category": category,
        "category_label": CATEGORY_LABELS.get(category, "Khác"),
        "note": row.get("note") or "",
        "pinned": bool(row.get("pinned")),
        "is_public": True if row.get("is_public") is None else bool(row.get("is_public")),
        "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        "created_human": created_at.strftime("%d/%m/%Y %H:%M") if isinstance(created_at, datetime) else "",
        "download_url": f"{base_url}/file/{file_id}",
        "share_url": f"{base_url}/f/{file_id}",
    }


def _compute_chunk_size(total_size: int, backend: str) -> int:
    if backend == "telegram":
        return CLIENT_CHUNK_SIZE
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
    fp = session.get("fingerprint")
    if fp and _FINGERPRINT_INDEX.get(fp) == session.get("upload_id"):
        _FINGERPRINT_INDEX.pop(fp, None)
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
# Pages: Home (User Space), Telegram Login, Share Page
# ============================================================


@router.get("/", response_class=HTMLResponse)
async def home_page(
    request: Request,
    cat: str = Query("all"),
    q: str = Query(""),
    sort: str = Query("newest"),
):
    site_cfg = await get_site_config()
    is_admin = bool(request.session.get("admin_id"))
    user_tg_account = await _get_logged_in_tg_account(request) if site_cfg["allow_user_tg_login"] else None
    can_upload = WEB_UPLOAD_ENABLED and site_cfg["allow_user_upload"]

    stats = None
    user_files = []
    cat_counts = {k: 0 for k in CATEGORY_LABELS}

    if user_tg_account:
        owner_id = int(user_tg_account["id"])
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
            WHERE space='user' AND owner_account_id=$1
            """,
            owner_id,
        )
        cat_rows = await Database.pool.fetch(
            """
            SELECT category, COUNT(*) AS cnt
            FROM files
            WHERE space='user' AND owner_account_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
            GROUP BY category
            """,
            owner_id,
        )
        total_active = 0
        for r in cat_rows:
            c = r["category"] or "other"
            cnt = int(r["cnt"] or 0)
            cat_counts[c] = cnt
            total_active += cnt
        cat_counts["all"] = total_active

        order_sql = {
            "newest": "pinned DESC, created_at DESC",
            "size": "pinned DESC, file_size DESC",
            "downloads": "pinned DESC, downloads DESC",
            "name": "pinned DESC, LOWER(name) ASC",
        }.get(sort, "pinned DESC, created_at DESC")

        if cat in CATEGORY_LABELS and cat != "all":
            rows = await Database.pool.fetch(
                f"""
                SELECT file_id, name, file_size, downloads, backend, space, folder, category,
                       note, pinned, is_public, expires_at, created_at
                FROM files
                WHERE space='user' AND owner_account_id=$1
                  AND category=$2 AND LOWER(name) LIKE LOWER($3)
                  AND (expires_at IS NULL OR expires_at > NOW())
                ORDER BY {order_sql}
                LIMIT 60
                """,
                owner_id,
                cat,
                f"%{q.strip()}%",
            )
        else:
            rows = await Database.pool.fetch(
                f"""
                SELECT file_id, name, file_size, downloads, backend, space, folder, category,
                       note, pinned, is_public, expires_at, created_at
                FROM files
                WHERE space='user' AND owner_account_id=$1
                  AND LOWER(name) LIKE LOWER($2)
                  AND (expires_at IS NULL OR expires_at > NOW())
                ORDER BY {order_sql}
                LIMIT 60
                """,
                owner_id,
                f"%{q.strip()}%",
            )
        base_url = get_public_base(request)
        user_files = [serialize_file(dict(r), base_url) for r in rows]

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "site_tagline": site_cfg["site_tagline"],
            "accent_color": site_cfg["accent_color"],
            "allow_user_upload": site_cfg["allow_user_upload"],
            "allow_user_tg_login": site_cfg["allow_user_tg_login"],
            "max_file_mb": MAX_FILE_MB,
            "can_upload": can_upload,
            "is_admin": is_admin,
            "tg_account": user_tg_account,
            "stats": stats,
            "used_human": format_bytes(stats["used_bytes"] if stats else 0),
            "user_files": user_files,
            "cat_counts": cat_counts,
            "category_labels": CATEGORY_LABELS,
            "current_cat": cat if cat in CATEGORY_LABELS else "all",
            "current_sort": sort,
            "query": q,
            "storage_backend": STORAGE_BACKEND,
            "db_backend": DB_BACKEND,
        },
    )


@router.get("/login", response_class=HTMLResponse)
async def user_tg_login_page(request: Request):
    site_cfg = await get_site_config()
    if not site_cfg["allow_user_tg_login"]:
        return RedirectResponse("/", status_code=302)
    if await _get_logged_in_tg_account(request):
        return RedirectResponse("/", status_code=302)

    # Reuse Admin's API_ID/API_HASH automatically if available so regular users only enter phone + OTP!
    admin_acc = await tg_drive.get_admin_account_row()
    has_shared_api = bool((API_ID and API_HASH) or (admin_acc and admin_acc.get("api_id") and admin_acc.get("api_hash")))

    return templates.TemplateResponse(
        request,
        "tg_login.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
            "allow_user_tg_login": True,
            "is_admin": bool(request.session.get("admin_id")),
            "has_env_api": has_shared_api,
            "default_api_id": API_ID or "",
            "auth_mode": "user",
        },
    )


@router.get("/f/{file_id}", response_class=HTMLResponse)
async def share_page(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, backend, space, folder, category,
               note, is_public, owner_account_id, expires_at, created_at
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp hoặc liên kết đã hết hạn.")

    is_admin = bool(request.session.get("admin_id"))
    tg_account = await _get_logged_in_tg_account(request)
    is_owner = tg_account and row.get("owner_account_id") == int(tg_account["id"])
    if row.get("is_public") is False and not is_admin and not is_owner:
        raise HTTPException(403, "Tệp này đang ở chế độ riêng tư và không được chia sẻ công khai.")

    site_cfg = await get_site_config()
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
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
            "is_admin": is_admin,
            "tg_account": tg_account,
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


async def _resolve_tg_actor(request: Request, mode: str) -> tuple[dict[str, Any], bool]:
    """Return (account_row, is_admin_mode) enforcing strict Admin vs User separation."""
    if mode == "admin":
        if not request.session.get("admin_id"):
            raise HTTPException(403, "Chỉ quản trị viên mới có quyền thực hiện thao tác này.")
        acc = await tg_drive.get_admin_account_row()
        if not acc:
            raise HTTPException(401, "Admin chưa kết nối tài khoản Telegram.")
        return acc, True

    site_cfg = await get_site_config()
    if not site_cfg["allow_user_tg_login"]:
        raise HTTPException(403, "Quản trị viên đã tắt tính năng đăng nhập Telegram cho người dùng.")
    acc = await _get_logged_in_tg_account(request)
    if not acc:
        raise HTTPException(401, "Vui lòng đăng nhập tài khoản Telegram của bạn trước.")
    return acc, False


@router.post("/api/tg/auth/send-code")
async def tg_auth_send_code(request: Request, payload: dict[str, Any] = Body(...)):
    mode = "admin" if str(payload.get("mode") or "user").strip() == "admin" else "user"
    if mode == "admin":
        if not request.session.get("admin_id"):
            raise HTTPException(403, "Chỉ quản trị viên mới có quyền kết nối tài khoản Telegram Admin.")
    else:
        site_cfg = await get_site_config()
        if not site_cfg["allow_user_tg_login"]:
            raise HTTPException(403, "Quản trị viên đã tắt đăng nhập Telegram cho người dùng.")

    phone = str(payload.get("phone") or "").strip()
    raw_api_id = str(payload.get("api_id") or "").strip()
    raw_api_hash = str(payload.get("api_hash") or "").strip()

    api_id = int(raw_api_id) if raw_api_id.isdigit() else API_ID
    api_hash = raw_api_hash or API_HASH

    # Reuse Admin's configured API_ID/API_HASH if user didn't supply one
    if not api_id or not api_hash:
        admin_acc = await tg_drive.get_admin_account_row()
        if admin_acc and admin_acc.get("api_id") and admin_acc.get("api_hash"):
            api_id = int(admin_acc["api_id"])
            api_hash = str(admin_acc["api_hash"])

    if not api_id or not api_hash:
        raise HTTPException(
            400,
            "Cần nhập API_ID và API_HASH lấy miễn phí từ https://my.telegram.org.",
        )

    try:
        token = await tg_drive.send_login_code(api_id, api_hash, phone, role=mode)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    return {"ok": True, "login_token": token, "mode": mode}


@router.post("/api/tg/auth/verify-code")
async def tg_auth_verify_code(request: Request, payload: dict[str, Any] = Body(...)):
    mode = "admin" if str(payload.get("mode") or "user").strip() == "admin" else "user"
    if mode == "admin" and not request.session.get("admin_id"):
        raise HTTPException(403, "Chỉ quản trị viên mới có quyền xác thực tài khoản Telegram Admin.")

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

    if mode == "user":
        request.session["tg_account_id"] = int(acc["id"])
    return {
        "ok": True,
        "mode": mode,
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
    mode = "admin" if str(payload.get("mode") or "user").strip() == "admin" else "user"
    if mode == "admin" and not request.session.get("admin_id"):
        raise HTTPException(403, "Chỉ quản trị viên mới có quyền xác thực tài khoản Telegram Admin.")

    token = str(payload.get("login_token") or "").strip()
    password = str(payload.get("password") or "")
    try:
        acc = await tg_drive.verify_login_2fa(token, password)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    if mode == "user":
        request.session["tg_account_id"] = int(acc["id"])
    return {
        "ok": True,
        "mode": mode,
        "account": {
            "id": acc["id"],
            "first_name": acc["first_name"],
            "username": acc["username"],
            "phone": acc["phone"],
            "storage_chat_title": acc["storage_chat_title"],
        },
    }


@router.post("/api/tg/logout")
async def tg_auth_logout(request: Request, payload: dict[str, Any] = Body(default={})):
    mode = "admin" if str((payload or {}).get("mode") or "user").strip() == "admin" else "user"
    if mode == "admin":
        if not request.session.get("admin_id"):
            raise HTTPException(403, "Không có quyền.")
        acc = await tg_drive.get_admin_account_row()
        if acc:
            await tg_drive.logout_account(int(acc["id"]))
        return {"ok": True}

    request.session.pop("tg_account_id", None)
    return {"ok": True}


@router.get("/api/tg/dialogs")
async def tg_list_dialogs(request: Request, mode: str = Query("admin")):
    acc, _ = await _resolve_tg_actor(request, mode)
    try:
        targets = await tg_drive.list_storage_targets(int(acc["id"]))
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return {
        "admin_current_id": acc["storage_chat_id"],
        "admin_current_title": acc["storage_chat_title"],
        "user_current_id": acc.get("user_storage_chat_id") or acc["storage_chat_id"],
        "user_current_title": acc.get("user_storage_chat_title") or acc["storage_chat_title"],
        "targets": targets,
    }


@router.post("/api/tg/create-channel")
async def tg_create_channel(request: Request, payload: dict[str, Any] = Body(...)):
    mode = "admin" if str(payload.get("mode") or "admin").strip() == "admin" else "user"
    acc, is_admin_mode = await _resolve_tg_actor(request, mode)
    title = str(payload.get("title") or "").strip()
    scope = str(payload.get("scope") or ("admin" if is_admin_mode else "user")).strip()
    try:
        created = await tg_drive.create_private_channel(int(acc["id"]), title)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    if is_admin_mode and scope in {"admin", "user"}:
        await tg_drive.set_storage_target(int(acc["id"]), created["id"], created["title"], scope=scope)
    elif not is_admin_mode:
        await tg_drive.set_storage_target(int(acc["id"]), created["id"], created["title"], scope="user")

    return {"ok": True, "channel": created, "scope": scope}


@router.post("/api/tg/storage")
async def tg_select_storage(request: Request, payload: dict[str, Any] = Body(...)):
    mode = "admin" if str(payload.get("mode") or "admin").strip() == "admin" else "user"
    acc, is_admin_mode = await _resolve_tg_actor(request, mode)
    chat_id = str(payload.get("chat_id") or "me").strip()
    title = str(payload.get("title") or "Tin nhắn đã lưu (Saved Messages)").strip()
    scope = "user" if (not is_admin_mode or str(payload.get("scope") or "admin").strip() == "user") else "admin"
    await tg_drive.set_storage_target(int(acc["id"]), chat_id, title, scope=scope)
    return {"ok": True, "scope": scope, "chat_id": chat_id, "title": title}


@router.get("/api/tg/messages")
async def tg_list_messages(
    request: Request,
    mode: str = Query("admin"),
    chat_id: Optional[str] = Query(None),
    limit: int = Query(30, ge=1, le=80),
):
    acc, _ = await _resolve_tg_actor(request, mode)
    selected_chat = chat_id or (acc["storage_chat_id"] if mode == "admin" else (acc.get("user_storage_chat_id") or acc["storage_chat_id"]))
    try:
        items = await tg_drive.list_telegram_files(int(acc["id"]), limit=limit, chat_id=selected_chat)
    except TelegramAuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    for item in items:
        item["size_human"] = format_bytes(item["size"])
    return {
        "chat_id": selected_chat,
        "storage_title": acc["storage_chat_title"],
        "files": items,
    }


@router.post("/api/tg/import")
async def tg_import_existing_message(request: Request, payload: dict[str, Any] = Body(...)):
    mode = "admin" if str(payload.get("mode") or "admin").strip() == "admin" else "user"
    acc, is_admin_mode = await _resolve_tg_actor(request, mode)

    space = "admin" if is_admin_mode else "user"
    folder = str(payload.get("folder") or "Mặc định").strip()[:60] or "Mặc định"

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
    category = classify_filename(name)
    manifest = {
        "account_id": int(acc["id"]),
        "volumes": [{"chat_id": chat_id, "message_id": message_id, "size": size}],
    }
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
    created_at = datetime.now(timezone.utc)

    await Database.pool.execute(
        """
        INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at,
                           owner_account_id, space, folder, category, note, pinned, is_public)
        VALUES ($1, $2, 'telegram', 'telegram:mtproto', $3, $4, $5, $6, $7, $8, $9, $10, '', FALSE, TRUE)
        """,
        file_id,
        json.dumps(manifest),
        name,
        size,
        expires_at,
        created_at,
        int(acc["id"]),
        space,
        folder,
        category,
    )

    row = {
        "file_id": file_id,
        "name": name,
        "file_size": size,
        "downloads": 0,
        "backend": "telegram",
        "space": space,
        "folder": folder,
        "category": category,
        "note": "",
        "pinned": False,
        "is_public": True,
        "expires_at": expires_at,
        "created_at": created_at,
    }
    return JSONResponse(serialize_file(row, get_public_base(request)), status_code=201)


# ============================================================
# Resumable Chunked Upload API (Pause / Resume / Offline Recovery)
# ============================================================


@router.post("/api/upload/init")
async def init_chunked_upload(request: Request, payload: dict[str, Any] = Body(...)):
    if not WEB_UPLOAD_ENABLED:
        raise HTTPException(403, "Tính năng tải lên qua web hiện đang bị tắt.")

    site_cfg = await get_site_config()
    is_admin = bool(request.session.get("admin_id"))
    req_space = str(payload.get("space") or "user").strip().lower()
    if req_space == "admin":
        if not is_admin:
            raise HTTPException(403, "Chỉ quản trị viên mới được tải tệp vào Kho cá nhân Admin.")
        space = "admin"
        tg_account = await tg_drive.get_admin_account_row()
        owner_account_id = int(tg_account["id"]) if tg_account else None
    else:
        if not site_cfg["allow_user_upload"] and not is_admin:
            raise HTTPException(403, "Quản trị viên đã tạm tắt quyền tải lên của người dùng.")
        space = "user"
        # If user logged in with their own Telegram account, upload to THEIR Telegram & assign ownership to them!
        # Otherwise (anonymous guest), upload to Admin's Telegram user channel seamlessly!
        user_tg = await _get_logged_in_tg_account(request) if site_cfg["allow_user_tg_login"] else None
        if user_tg:
            tg_account = user_tg
            owner_account_id = int(user_tg["id"])
        else:
            tg_account = await tg_drive.get_admin_account_row()
            owner_account_id = None

    if tg_account:
        effective_backend = "telegram"
    else:
        effective_backend = "s3" if (STORAGE_BACKEND == "s3" and s3 is not None) else "local"

    filename = safe_filename(str(payload.get("filename") or ""))
    folder = str(payload.get("folder") or "Mặc định").strip()[:60] or "Mặc định"
    note = str(payload.get("note") or "").strip()[:300]
    is_public = True if payload.get("is_public") is None else bool(payload.get("is_public"))
    fingerprint = str(payload.get("fingerprint") or "").strip()[:128]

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

    # Check if an interrupted upload with the same fingerprint can be resumed
    owner_scope = f"admin" if space == "admin" else f"u:{tg_account['id'] if tg_account else 'anon'}"
    scoped_fp = f"{owner_scope}:{fingerprint}" if fingerprint else ""

    async with _SESSION_LOCK:
        await _prune_stale_sessions()
        if scoped_fp and scoped_fp in _FINGERPRINT_INDEX:
            existing_id = _FINGERPRINT_INDEX[scoped_fp]
            existing = _UPLOAD_SESSIONS.get(existing_id)
            if existing and existing["expected_size"] == total_size and existing["backend"] == effective_backend:
                existing["updated_at"] = time.monotonic()
                return {
                    "upload_id": existing_id,
                    "file_id": existing["file_id"],
                    "backend": existing["backend"],
                    "chunk_size": existing["chunk_size"],
                    "total_chunks": existing["total_chunks"],
                    "completed_parts": sorted(existing["parts"].keys()),
                    "received_bytes": existing["received_bytes"],
                    "resumed": True,
                }

    file_id = uuid.uuid4().hex
    if not filename:
        filename = f"{file_id}.bin"

    upload_id = uuid.uuid4().hex
    key = uuid.uuid4().hex
    chunk_size = _compute_chunk_size(total_size, effective_backend)
    total_chunks = max(1, math.ceil(total_size / chunk_size))

    session: dict[str, Any] = {
        "upload_id": upload_id,
        "file_id": file_id,
        "name": filename,
        "expected_size": total_size,
        "received_bytes": 0,
        "ttl": ttl,
        "backend": effective_backend,
        "space": space,
        "folder": folder,
        "note": note,
        "is_public": is_public,
        "owner_account_id": owner_account_id,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "fingerprint": scoped_fp,
        "parts": {},
        "lock": asyncio.Lock(),
        "updated_at": time.monotonic(),
    }

    if effective_backend == "telegram":
        try:
            uploader = await tg_drive.create_volume_uploader(
                int(tg_account["id"]), filename, total_size, space=space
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
        _UPLOAD_SESSIONS[upload_id] = session
        if scoped_fp:
            _FINGERPRINT_INDEX[scoped_fp] = upload_id

    return {
        "upload_id": upload_id,
        "file_id": file_id,
        "backend": effective_backend,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "completed_parts": [],
        "received_bytes": 0,
        "resumed": False,
    }


@router.get("/api/upload/status/{upload_id}")
async def get_upload_status(upload_id: str):
    session = _UPLOAD_SESSIONS.get(upload_id)
    if not session:
        raise HTTPException(404, "Phiên tải lên không tồn tại hoặc đã hết hạn.")
    return {
        "upload_id": upload_id,
        "backend": session["backend"],
        "chunk_size": session["chunk_size"],
        "total_chunks": session["total_chunks"],
        "completed_parts": sorted(session["parts"].keys()),
        "received_bytes": session["received_bytes"],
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
        if part_number in session["parts"]:
            return {
                "ok": True,
                "part_number": part_number,
                "received_bytes": session["received_bytes"],
                "skipped": True,
            }

        if session["backend"] == "telegram":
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
            session["parts"][part_number] = len(data)
            session["received_bytes"] += len(data)
        else:
            resp = await asyncio.to_thread(
                s3.upload_part,
                Bucket=AWS_S3_BUCKET_NAME,
                Key=session["stored_path"],
                PartNumber=part_number,
                UploadId=session["multipart_id"],
                Body=data,
            )
            session["parts"][part_number] = {"etag": resp["ETag"], "size": len(data)}
            session["received_bytes"] += len(data)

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
        category = classify_filename(session["name"])

        try:
            await Database.pool.execute(
                """
                INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at,
                                   owner_account_id, space, folder, category, note, pinned, is_public)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, FALSE, $14)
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
                session["space"],
                session["folder"],
                category,
                session["note"],
                session["is_public"],
            )
            if session["space"] == "admin":
                await Database.pool.execute(
                    "INSERT INTO folders (space, name) VALUES ('admin', $1) ON CONFLICT (space, name) DO NOTHING",
                    session["folder"],
                )
        except Exception:
            if backend == "local":
                Path(stored_path).unlink(missing_ok=True)
            raise
        finally:
            fp = session.get("fingerprint")
            if fp and _FINGERPRINT_INDEX.get(fp) == upload_id:
                _FINGERPRINT_INDEX.pop(fp, None)
            _UPLOAD_SESSIONS.pop(upload_id, None)

    row = {
        "file_id": session["file_id"],
        "name": session["name"],
        "file_size": total_size,
        "downloads": 0,
        "backend": backend,
        "space": session["space"],
        "folder": session["folder"],
        "category": category,
        "note": session["note"],
        "pinned": False,
        "is_public": session["is_public"],
        "expires_at": expires_at,
        "created_at": created_at,
    }
    return JSONResponse(serialize_file(row, get_public_base(request)), status_code=201)


@router.delete("/api/upload/{upload_id}")
async def cancel_chunked_upload(upload_id: str):
    session = _UPLOAD_SESSIONS.pop(upload_id, None)
    if session:
        await _abort_session(session)
    return {"ok": True}


# ============================================================
# Remote URL / Google Drive Transfer & Auto-Sync APIs
# ============================================================


@router.post("/api/remote/inspect")
async def remote_inspect_url(request: Request, payload: dict[str, Any] = Body(...)):
    url = str(payload.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "Vui lòng dán đường dẫn Google Drive hoặc link tệp trực tiếp.")
    try:
        info = await remote_manager.inspect_url(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(400, f"Không thể dò đường dẫn: {exc}") from exc
    return info


@router.post("/api/remote/start")
async def remote_start_transfer(request: Request, payload: dict[str, Any] = Body(...)):
    site_cfg = await get_site_config()
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request) if site_cfg["allow_user_tg_login"] else None

    url = str(payload.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "Vui lòng nhập đường dẫn nguồn.")

    req_space = str(payload.get("space") or "user").strip().lower()
    if req_space == "admin":
        if not is_admin:
            raise HTTPException(403, "Chỉ quản trị viên mới được đồng bộ vào Kho cá nhân Admin.")
        space = "admin"
        tg_account = await tg_drive.get_admin_account_row()
        owner_account_id = int(tg_account["id"]) if tg_account else None
        background_allowed = True
    else:
        if not site_cfg["allow_user_upload"] and not is_admin:
            raise HTTPException(403, "Quản trị viên đã tạm tắt tính năng tải lên công khai.")
        space = "user"
        if user_tg:
            tg_account = user_tg
            owner_account_id = int(user_tg["id"])
            background_allowed = True  # Logged-in Telegram user can close browser!
        else:
            tg_account = await tg_drive.get_admin_account_row()
            owner_account_id = None
            background_allowed = is_admin  # Guest MUST keep page open (heartbeat anti-spam)!

    folder = str(payload.get("folder") or "Mặc định").strip()[:60] or "Mặc định"
    note = str(payload.get("note") or "").strip()[:240]
    is_public = True if payload.get("is_public") is None else bool(payload.get("is_public"))
    auto_sync = bool(payload.get("auto_sync"))
    try:
        ttl = int(payload.get("ttl") or 0)
        interval_minutes = max(5, min(1440, int(payload.get("interval_minutes") or 30)))
    except (TypeError, ValueError):
        raise HTTPException(400, "Tham số thời gian không hợp lệ.")

    try:
        kind, drive_id = detect_url_kind(url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    watch_id = None
    watch_created = None
    if auto_sync:
        if not background_allowed:
            raise HTTPException(
                401,
                "Cần đăng nhập tài khoản Telegram (hoặc Admin) để bật tự động đồng bộ thư mục Drive định kỳ.",
            )
        if kind != "gdrive_folder" or not drive_id:
            raise HTTPException(400, "Tính năng tự động đồng bộ chỉ áp dụng cho đường dẫn thư mục Google Drive.")

        existing_w = await Database.pool.fetchrow(
            "SELECT id FROM sync_watches WHERE space=$1 AND drive_folder_id=$2 AND COALESCE(owner_account_id, -1)=COALESCE($3, -1)",
            space,
            drive_id,
            owner_account_id,
        )
        if existing_w:
            watch_id = int(existing_w["id"])
            await Database.pool.execute(
                "UPDATE sync_watches SET target_folder=$1, interval_minutes=$2, is_public=$3, enabled=TRUE WHERE id=$4",
                folder,
                interval_minutes,
                is_public,
                watch_id,
            )
        else:
            row = await Database.pool.fetchrow(
                """
                INSERT INTO sync_watches
                  (space, owner_account_id, source_url, drive_folder_id, source_title, target_folder,
                   interval_minutes, is_public, enabled, synced_keys, last_synced_count, last_error, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE, '[]', 0, '', $9)
                RETURNING id
                """,
                space,
                owner_account_id,
                url,
                drive_id,
                folder,
                folder,
                interval_minutes,
                is_public,
                datetime.now(timezone.utc),
            )
            watch_id = int(row["id"])
        watch_created = {"id": watch_id, "interval_minutes": interval_minutes}

    try:
        job = await remote_manager.start_job(
            source_url=url,
            space=space,
            folder=folder,
            ttl=ttl,
            is_public=is_public,
            note=note,
            base_url=get_public_base(request),
            client_ip=client_ip(request),
            is_admin=is_admin,
            tg_account=tg_account,
            owner_account_id=owner_account_id,
            background_allowed=background_allowed,
            watch_id=watch_id,
        )
    except RuntimeError as exc:
        raise HTTPException(429, str(exc)) from exc

    return JSONResponse({"ok": True, "job": job, "watch": watch_created}, status_code=202)


@router.get("/api/remote/jobs")
async def remote_list_jobs(request: Request, space: str = Query("user")):
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request)
    owner_id = int(user_tg["id"]) if user_tg else None
    jobs = remote_manager.list_jobs(
        is_admin=is_admin,
        space="admin" if (space == "admin" and is_admin) else "user",
        owner_account_id=owner_id,
        client_ip=client_ip(request),
    )
    return {"jobs": jobs}


@router.post("/api/remote/jobs/{job_id}/heartbeat")
async def remote_job_heartbeat(job_id: str):
    job = remote_manager.heartbeat(job_id)
    if not job:
        raise HTTPException(404, "Không tìm thấy tiến trình.")
    return {"ok": True, "job": job}


@router.post("/api/remote/jobs/{job_id}/cancel")
async def remote_job_cancel(job_id: str):
    ok = remote_manager.cancel_job(job_id)
    if not ok:
        raise HTTPException(404, "Không tìm thấy tiến trình.")
    return {"ok": True}


@router.get("/api/remote/syncs")
async def remote_list_sync_watches(request: Request, space: str = Query("admin")):
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request)
    if space == "admin":
        if not is_admin:
            raise HTTPException(403, "Không có quyền.")
        rows = await Database.pool.fetch(
            "SELECT * FROM sync_watches WHERE space='admin' ORDER BY id DESC"
        )
    else:
        if not user_tg and not is_admin:
            return {"watches": []}
        rows = await Database.pool.fetch(
            "SELECT * FROM sync_watches WHERE space='user' AND owner_account_id=$1 ORDER BY id DESC",
            int(user_tg["id"]),
        )
    watches = []
    for r in rows:
        w = dict(r)
        lc = w.get("last_checked_at")
        watches.append(
            {
                "id": w["id"],
                "source_url": w["source_url"],
                "drive_folder_id": w["drive_folder_id"],
                "target_folder": w["target_folder"],
                "interval_minutes": w["interval_minutes"],
                "is_public": bool(w.get("is_public", True)),
                "enabled": bool(w.get("enabled", True)),
                "last_synced_count": int(w.get("last_synced_count") or 0),
                "last_error": w.get("last_error") or "",
                "last_checked_human": lc.strftime("%d/%m/%Y %H:%M UTC") if isinstance(lc, datetime) else "Chưa chạy",
            }
        )
    return {"watches": watches}


@router.post("/api/remote/syncs/{watch_id}/toggle")
async def remote_toggle_sync_watch(watch_id: int, request: Request):
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request)
    row = await Database.pool.fetchrow("SELECT * FROM sync_watches WHERE id=$1", watch_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy lịch đồng bộ.")
    if not is_admin and (row["space"] == "admin" or not user_tg or row.get("owner_account_id") != int(user_tg["id"])):
        raise HTTPException(403, "Không có quyền.")
    next_state = not bool(row.get("enabled", True))
    await Database.pool.execute("UPDATE sync_watches SET enabled=$1 WHERE id=$2", next_state, watch_id)
    return {"ok": True, "enabled": next_state}


@router.post("/api/remote/syncs/{watch_id}/run")
async def remote_run_sync_watch_now(watch_id: int, request: Request):
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request)
    row = await Database.pool.fetchrow("SELECT * FROM sync_watches WHERE id=$1", watch_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy lịch đồng bộ.")
    if not is_admin and (row["space"] == "admin" or not user_tg or row.get("owner_account_id") != int(user_tg["id"])):
        raise HTTPException(403, "Không có quyền.")
    job = await remote_manager.trigger_watch_now(watch_id, get_public_base(request))
    return {"ok": True, "job": job}


@router.delete("/api/remote/syncs/{watch_id}")
async def remote_delete_sync_watch(watch_id: int, request: Request):
    is_admin = bool(request.session.get("admin_id"))
    user_tg = await _get_logged_in_tg_account(request)
    row = await Database.pool.fetchrow("SELECT * FROM sync_watches WHERE id=$1", watch_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy lịch đồng bộ.")
    if not is_admin and (row["space"] == "admin" or not user_tg or row.get("owner_account_id") != int(user_tg["id"])):
        raise HTTPException(403, "Không có quyền.")
    await Database.pool.execute("DELETE FROM sync_watches WHERE id=$1", watch_id)
    return {"ok": True}


# ============================================================
# File CRUD, Bulk Actions & Metadata APIs
# ============================================================


@router.get("/api/files")
async def list_recent_files(
    request: Request,
    space: str = Query("user"),
    limit: int = Query(50, ge=1, le=200),
):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        return {"files": []}

    if space == "admin":
        if not is_admin:
            raise HTTPException(403, "Không có quyền truy cập Kho cá nhân Admin.")
        rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, space, folder, category,
                   note, pinned, is_public, expires_at, created_at
            FROM files
            WHERE space='admin' AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY pinned DESC, created_at DESC
            LIMIT $1
            """,
            limit,
        )
    elif tg_account and not is_admin:
        rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, space, folder, category,
                   note, pinned, is_public, expires_at, created_at
            FROM files
            WHERE space='user' AND owner_account_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY pinned DESC, created_at DESC
            LIMIT $2
            """,
            int(tg_account["id"]),
            limit,
        )
    else:
        rows = await Database.pool.fetch(
            """
            SELECT file_id, name, file_size, downloads, backend, space, folder, category,
                   note, pinned, is_public, expires_at, created_at
            FROM files
            WHERE space='user' AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    base_url = get_public_base(request)
    return {"files": [serialize_file(dict(r), base_url) for r in rows]}


@router.patch("/api/files/{file_id}")
async def update_file_meta(file_id: str, request: Request, payload: dict[str, Any] = Body(...)):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập để chỉnh sửa tệp.")

    row = await Database.pool.fetchrow("SELECT * FROM files WHERE file_id=$1", file_id)
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")

    if not is_admin and (row.get("space") == "admin" or row.get("owner_account_id") != int(tg_account["id"])):
        raise HTTPException(403, "Bạn không có quyền chỉnh sửa tệp này.")

    new_name = safe_filename(str(payload.get("name"))) if payload.get("name") is not None else row["name"]
    if not new_name:
        new_name = row["name"]
    new_cat = classify_filename(new_name)
    new_folder = (
        (str(payload.get("folder")).strip()[:60] or "Mặc định")
        if payload.get("folder") is not None
        else (row.get("folder") or "Mặc định")
    )
    new_note = (
        str(payload.get("note")).strip()[:300]
        if payload.get("note") is not None
        else (row.get("note") or "")
    )
    new_pinned = bool(payload["pinned"]) if "pinned" in payload else bool(row.get("pinned"))
    new_public = bool(payload["is_public"]) if "is_public" in payload else (True if row.get("is_public") is None else bool(row.get("is_public")))

    await Database.pool.execute(
        """
        UPDATE files
        SET name=$1, category=$2, folder=$3, note=$4, pinned=$5, is_public=$6
        WHERE file_id=$7
        """,
        new_name,
        new_cat,
        new_folder,
        new_note,
        new_pinned,
        new_public,
        file_id,
    )
    if row.get("space") == "admin":
        await Database.pool.execute(
            "INSERT INTO folders (space, name) VALUES ('admin', $1) ON CONFLICT (space, name) DO NOTHING",
            new_folder,
        )

    updated = await Database.pool.fetchrow("SELECT * FROM files WHERE file_id=$1", file_id)
    return serialize_file(dict(updated), get_public_base(request))


@router.delete("/api/files/{file_id}")
async def delete_own_file(file_id: str, request: Request):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập để xóa tệp.")

    row = await Database.pool.fetchrow(
        "SELECT file_id, path, backend, space, owner_account_id FROM files WHERE file_id=$1",
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")

    if not is_admin and (row.get("space") == "admin" or row.get("owner_account_id") != int(tg_account["id"])):
        raise HTTPException(403, "Bạn không có quyền xóa tệp của tài khoản khác.")

    await Database.pool.execute(
        "UPDATE files SET expires_at=NOW(), delete_pending=TRUE WHERE file_id=$1",
        file_id,
    )
    await purge(file_id, row["path"], row.get("backend"))
    return {"ok": True, "file_id": file_id}


@router.post("/api/files/bulk-delete")
async def bulk_delete_files(request: Request, payload: dict[str, Any] = Body(...)):
    tg_account = await _get_logged_in_tg_account(request)
    is_admin = bool(request.session.get("admin_id"))
    if not tg_account and not is_admin:
        raise HTTPException(401, "Vui lòng đăng nhập để xóa tệp.")

    file_ids = [str(fid).strip() for fid in (payload.get("file_ids") or []) if str(fid).strip()]
    if not file_ids:
        raise HTTPException(400, "Chưa chọn tệp nào để xóa.")

    deleted = []
    for fid in file_ids[:100]:
        row = await Database.pool.fetchrow(
            "SELECT file_id, path, backend, space, owner_account_id FROM files WHERE file_id=$1",
            fid,
        )
        if not row:
            continue
        if not is_admin and (row.get("space") == "admin" or row.get("owner_account_id") != int(tg_account["id"])):
            continue
        await Database.pool.execute(
            "UPDATE files SET expires_at=NOW(), delete_pending=TRUE WHERE file_id=$1",
            fid,
        )
        try:
            await purge(fid, row["path"], row.get("backend"))
        except Exception:
            logging.exception("Bulk delete pending for %s", fid)
        deleted.append(fid)

    return {"ok": True, "deleted": deleted, "count": len(deleted)}


@router.get("/api/files/{file_id}")
async def get_file_metadata(file_id: str, request: Request):
    row = await Database.pool.fetchrow(
        """
        SELECT file_id, name, file_size, downloads, backend, space, folder, category,
               note, pinned, is_public, owner_account_id, expires_at, created_at
        FROM files
        WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())
        """,
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")
    is_admin = bool(request.session.get("admin_id"))
    tg_account = await _get_logged_in_tg_account(request)
    is_owner = tg_account and row.get("owner_account_id") == int(tg_account["id"])
    if row.get("is_public") is False and not is_admin and not is_owner:
        raise HTTPException(403, "Tệp đang ở chế độ riêng tư.")
    return serialize_file(dict(row), get_public_base(request))


# ============================================================
# Direct Download / Resumable Stream Endpoint (HTTP 206 + ETag)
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
        """SELECT path, name, file_size, backend, is_public, owner_account_id FROM files
           WHERE file_id=$1 AND (expires_at IS NULL OR expires_at > NOW())""",
        file_id,
    )
    if not row:
        raise HTTPException(404, "Không tìm thấy tệp.")

    is_admin = bool(request.session.get("admin_id"))
    tg_account = await _get_logged_in_tg_account(request)
    is_owner = tg_account and row.get("owner_account_id") == int(tg_account["id"])
    if row.get("is_public") is False and not is_admin and not is_owner:
        raise HTTPException(403, "Tệp này đang ở chế độ riêng tư.")

    headers = {
        "Cache-Control": "private, max-age=0, must-revalidate",
        "ETag": f'"{file_id}"',
        "Accept-Ranges": "bytes",
    }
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
