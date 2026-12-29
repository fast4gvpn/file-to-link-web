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
import os
from typing import Optional

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from passlib.hash import argon2

from admin.auth import admin_required
from admin.settings_store import VALID_ACCENTS, get_site_config, set_setting
from api.routes import CATEGORY_LABELS, format_bytes, get_public_base, serialize_file
from app.client_ip import client_ip
from app.state import purge
from app.tg_storage import tg_drive
from cache.redis import limited
from config import API_HASH, API_ID
from db.database import Database

router = APIRouter(prefix="/admin", tags=["admin"])
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "admin", "templates"))


@router.get("")
async def admin_root():
    return RedirectResponse("/admin/", status_code=302)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    site_cfg = await get_site_config()
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
        },
    )


@router.post("/login")
async def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
):
    ip = client_ip(request)
    if await limited(f"rate:admin:{ip}", 10, 60):
        raise HTTPException(
            429,
            "Quá nhiều lần đăng nhập thất bại. Vui lòng thử lại sau 1 phút.",
            headers={"Retry-After": "60"},
        )
    admin = await Database.pool.fetchrow(
        "SELECT id, password_hash FROM admins WHERE email=$1",
        email,
    )

    if not admin or not await asyncio.to_thread(argon2.verify, password, admin["password_hash"]):
        site_cfg = await get_site_config()
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "site_name": site_cfg["site_name"],
                "accent_color": site_cfg["accent_color"],
                "error": "Email hoặc mật khẩu không chính xác.",
            },
            status_code=401,
        )

    request.session["admin_id"] = admin["id"]
    return RedirectResponse("/admin/", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    request.session.pop("admin_id", None)
    return RedirectResponse("/admin/login", status_code=303)


# ============================================================
# Tab 1: Kho cá nhân Admin (Admin Vault - space='admin')
# ============================================================


@router.get("/", response_class=HTMLResponse)
async def admin_vault(
    request: Request,
    cat: str = Query("all"),
    folder: str = Query("all"),
    q: str = Query(""),
    sort: str = Query("newest"),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    site_cfg = await get_site_config()
    tg_account = await tg_drive.get_account_row()

    stats = await Database.pool.fetchrow(
        """
        SELECT
          COUNT(*) AS total_files,
          COALESCE(SUM(file_size), 0) AS used_bytes,
          COALESCE(SUM(downloads), 0) AS total_downloads,
          COUNT(*) FILTER (WHERE is_public = TRUE) AS public_files
        FROM files
        WHERE space='admin' AND (expires_at IS NULL OR expires_at > NOW())
        """
    )

    # Category breakdown for Admin Vault
    cat_rows = await Database.pool.fetch(
        """
        SELECT category, COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS bytes
        FROM files
        WHERE space='admin' AND (expires_at IS NULL OR expires_at > NOW())
        GROUP BY category
        """
    )
    cat_stats = {k: {"count": 0, "bytes": 0, "size_human": "0 B"} for k in CATEGORY_LABELS}
    total_cnt = 0
    total_bytes = 0
    for r in cat_rows:
        c = r["category"] or "other"
        cnt = int(r["cnt"] or 0)
        b = int(r["bytes"] or 0)
        if c not in cat_stats:
            c = "other"
        cat_stats[c]["count"] += cnt
        cat_stats[c]["bytes"] += b
        cat_stats[c]["size_human"] = format_bytes(cat_stats[c]["bytes"])
        total_cnt += cnt
        total_bytes += b
    cat_stats["all"] = {"count": total_cnt, "bytes": total_bytes, "size_human": format_bytes(total_bytes)}

    # Folder list + counts
    folder_rows = await Database.pool.fetch(
        """
        SELECT f.name,
               COUNT(fl.file_id) AS file_count
        FROM folders f
        LEFT JOIN files fl
          ON fl.space='admin' AND fl.folder = f.name AND (fl.expires_at IS NULL OR fl.expires_at > NOW())
        WHERE f.space='admin'
        GROUP BY f.name
        ORDER BY CASE WHEN f.name='Mặc định' THEN 0 ELSE 1 END, LOWER(f.name) ASC
        """
    )
    folders = [{"name": r["name"], "count": int(r["file_count"] or 0)} for r in folder_rows]

    order_sql = {
        "newest": "pinned DESC, created_at DESC",
        "size": "pinned DESC, file_size DESC",
        "downloads": "pinned DESC, downloads DESC",
        "name": "pinned DESC, LOWER(name) ASC",
    }.get(sort, "pinned DESC, created_at DESC")

    conditions = ["space='admin'", "(expires_at IS NULL OR expires_at > NOW())"]
    params: list = []
    if cat in CATEGORY_LABELS and cat != "all":
        params.append(cat)
        conditions.append(f"category=${len(params)}")
    if folder and folder != "all":
        params.append(folder)
        conditions.append(f"folder=${len(params)}")
    if q.strip():
        params.append(f"%{q.strip()}%")
        conditions.append(f"(LOWER(name) LIKE LOWER(${len(params)}) OR LOWER(note) LIKE LOWER(${len(params)}))")

    where_sql = " AND ".join(conditions)
    file_rows = await Database.pool.fetch(
        f"""
        SELECT file_id, name, file_size, downloads, backend, space, folder, category,
               note, pinned, is_public, expires_at, created_at
        FROM files
        WHERE {where_sql}
        ORDER BY {order_sql}
        LIMIT 200
        """,
        *params,
    )

    base_url = get_public_base(request)
    files = [serialize_file(dict(r), base_url) for r in file_rows]

    return templates.TemplateResponse(
        request,
        "admin_vault.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
            "is_admin": True,
            "tg_account": tg_account,
            "stats": stats,
            "used_human": format_bytes(stats["used_bytes"] if stats else 0),
            "cat_stats": cat_stats,
            "category_labels": CATEGORY_LABELS,
            "folders": folders,
            "files": files,
            "current_cat": cat if cat in CATEGORY_LABELS else "all",
            "current_folder": folder,
            "current_sort": sort,
            "query": q,
        },
    )


@router.post("/folders")
async def create_admin_folder(
    payload: dict = Body(...),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        raise HTTPException(401, "Chưa đăng nhập quản trị.")
    name = str(payload.get("name") or "").strip()[:60]
    if not name or name.lower() == "all":
        raise HTTPException(400, "Tên thư mục không hợp lệ.")
    await Database.pool.execute(
        "INSERT INTO folders (space, name) VALUES ('admin', $1) ON CONFLICT (space, name) DO NOTHING",
        name,
    )
    return {"ok": True, "name": name}


@router.delete("/folders/{folder_name}")
async def delete_admin_folder(
    folder_name: str,
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        raise HTTPException(401, "Chưa đăng nhập quản trị.")
    clean = folder_name.strip()
    if clean == "Mặc định":
        raise HTTPException(400, "Không thể xóa thư mục Mặc định.")
    await Database.pool.execute(
        "UPDATE files SET folder='Mặc định' WHERE space='admin' AND folder=$1",
        clean,
    )
    await Database.pool.execute(
        "DELETE FROM folders WHERE space='admin' AND name=$1",
        clean,
    )
    return {"ok": True}


# ============================================================
# Tab 2: Quản lý tệp người dùng (User Files - space='user')
# ============================================================


@router.get("/users", response_class=HTMLResponse)
async def user_files_dashboard(
    request: Request,
    q: Optional[str] = None,
    cat: str = Query("all"),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    site_cfg = await get_site_config()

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
        WHERE space='user'
        """
    )

    conditions = ["f.space='user'", "LOWER(f.name) LIKE LOWER($1)"]
    params: list = [f"%{q or ''}%"]
    if cat in CATEGORY_LABELS and cat != "all":
        params.append(cat)
        conditions.append(f"f.category=${len(params)}")

    where_sql = " AND ".join(conditions)
    files = await Database.pool.fetch(
        f"""
        SELECT f.file_id, f.name, f.file_size, f.downloads, f.backend, f.category,
               f.expires_at, (f.expires_at IS NOT NULL AND f.expires_at <= NOW()) AS expired,
               t.first_name AS owner_name, t.username AS owner_username
        FROM files f
        LEFT JOIN tg_accounts t ON t.id = f.owner_account_id
        WHERE {where_sql}
        ORDER BY f.created_at DESC
        LIMIT 80
        """,
        *params,
    )
    for item in files:
        item["size_human"] = format_bytes(item.get("file_size"))
        item["category_label"] = CATEGORY_LABELS.get(item.get("category") or "other", "Khác")

    top_files = await Database.pool.fetch(
        """
        SELECT name, downloads
        FROM files WHERE space='user'
        ORDER BY downloads DESC
        LIMIT 5
        """
    )

    recent_files = await Database.pool.fetch(
        """
        SELECT name, created_at
        FROM files WHERE space='user'
        ORDER BY created_at DESC
        LIMIT 5
        """
    )

    expiring_files = await Database.pool.fetch(
        """
        SELECT name, expires_at
        FROM files
        WHERE space='user' AND expires_at IS NOT NULL AND expires_at > NOW()
        ORDER BY expires_at ASC
        LIMIT 5
        """
    )

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
            "is_admin": True,
            "stats": stats,
            "used_human": format_bytes(stats["used_bytes"] if stats else 0),
            "files": files,
            "top_files": top_files,
            "recent_files": recent_files,
            "expiring_files": expiring_files,
            "category_labels": CATEGORY_LABELS,
            "current_cat": cat if cat in CATEGORY_LABELS else "all",
            "query": q or "",
        },
    )


@router.get("/telegram", response_class=HTMLResponse)
async def admin_telegram_page(
    request: Request,
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    site_cfg = await get_site_config()
    tg_account = await tg_drive.get_account_row()
    return templates.TemplateResponse(
        request,
        "admin_telegram.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "accent_color": site_cfg["accent_color"],
            "is_admin": True,
            "tg_account": tg_account,
            "has_env_api": bool(API_ID and API_HASH),
            "default_api_id": API_ID or "",
        },
    )


# ============================================================
# Tab 3: Cài đặt & Tùy biến giao diện (Settings)
# ============================================================


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    saved: int = Query(0),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    site_cfg = await get_site_config()

    stats = await Database.pool.fetchrow(
        """
        SELECT
          COALESCE(SUM(file_size), 0) AS used_bytes,
          COUNT(*) AS total_files,
          COALESCE(MAX(file_size), 0) AS largest_file,
          COUNT(*) FILTER (WHERE space='admin') AS admin_files,
          COUNT(*) FILTER (WHERE space='user') AS user_files
        FROM files
        """
    )

    cat_rows = await Database.pool.fetch(
        """
        SELECT category, COUNT(*) AS cnt, COALESCE(SUM(file_size), 0) AS bytes
        FROM files
        GROUP BY category
        """
    )
    total_b = max(1, int(stats["used_bytes"] or 0))
    breakdown = []
    by_cat = {r["category"]: (int(r["cnt"] or 0), int(r["bytes"] or 0)) for r in cat_rows}
    for key in ("video", "image", "audio", "document", "archive", "other"):
        cnt, b = by_cat.get(key, (0, 0))
        breakdown.append(
            {
                "key": key,
                "label": CATEGORY_LABELS[key],
                "count": cnt,
                "size_human": format_bytes(b),
                "pct": round((b / total_b) * 100, 1) if stats["used_bytes"] else 0,
            }
        )

    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "request": request,
            "site_name": site_cfg["site_name"],
            "site_tagline": site_cfg["site_tagline"],
            "accent_color": site_cfg["accent_color"],
            "allow_user_upload": site_cfg["allow_user_upload"],
            "allow_user_tg_login": site_cfg["allow_user_tg_login"],
            "cleanup_enabled": site_cfg["cleanup_enabled"],
            "is_admin": True,
            "used_human": format_bytes(stats["used_bytes"]),
            "largest_human": format_bytes(stats["largest_file"]),
            "total_files": stats["total_files"],
            "admin_files": stats["admin_files"],
            "user_files": stats["user_files"],
            "breakdown": breakdown,
            "saved": bool(saved),
        },
    )


@router.post("/settings/save")
async def save_settings(
    site_name: str = Form("TeleDrive"),
    site_tagline: str = Form(""),
    accent_color: str = Form("sky"),
    allow_user_upload: bool = Form(False),
    allow_user_tg_login: bool = Form(False),
    cleanup_enabled: bool = Form(False),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    clean_name = site_name.strip()[:40] or "TeleDrive"
    clean_tagline = site_tagline.strip()[:220] or "Kho lưu trữ đám mây không giới hạn qua Telegram."
    clean_accent = accent_color if accent_color in VALID_ACCENTS else "sky"

    await set_setting("site_name", clean_name)
    await set_setting("site_tagline", clean_tagline)
    await set_setting("accent_color", clean_accent)
    await set_setting("allow_user_upload", "true" if allow_user_upload else "false")
    await set_setting("allow_user_tg_login", "true" if allow_user_tg_login else "false")
    await set_setting("cleanup_enabled", "true" if cleanup_enabled else "false")
    return RedirectResponse("/admin/settings?saved=1", status_code=303)


@router.post("/file/{file_id}/delete")
async def delete_file(file_id: str, request: Request, auth=Depends(admin_required)):
    if isinstance(auth, RedirectResponse):
        return auth

    row = await Database.pool.fetchrow(
        "UPDATE files SET expires_at=NOW(), delete_pending=TRUE WHERE file_id=$1 RETURNING path, backend, space",
        file_id,
    )
    if row:
        try:
            await purge(file_id, row["path"], row.get("backend"))
        except Exception as exc:
            logging.exception("Admin deletion pending")
            raise HTTPException(503, "Đã vô hiệu hóa liên kết. Hệ thống sẽ tự thử xóa tệp lại sau.") from exc

    target = "/admin/users" if (row and row.get("space") == "user") else "/admin/"
    return RedirectResponse(target, status_code=303)


@router.post("/file/{file_id}/disable")
async def disable_file(file_id: str, auth=Depends(admin_required)):
    if isinstance(auth, RedirectResponse):
        return auth

    row = await Database.pool.fetchrow(
        "UPDATE files SET expires_at = NOW() WHERE file_id=$1 RETURNING space",
        file_id,
    )
    target = "/admin/users" if (row and row.get("space") == "user") else "/admin/"
    return RedirectResponse(target, status_code=303)
