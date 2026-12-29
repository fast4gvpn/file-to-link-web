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

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from passlib.hash import argon2

from admin.auth import admin_required
from admin.settings_store import get_setting, set_setting
from app.client_ip import client_ip
from app.state import purge
from cache.redis import limited
from config import SITE_NAME
from db.database import STORAGE_TARGET, Database

router = APIRouter(prefix="/admin", tags=["admin"])
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "admin", "templates"))


@router.get("")
async def admin_root():
    return RedirectResponse("/admin/", status_code=302)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"request": request, "site_name": SITE_NAME})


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
        return templates.TemplateResponse(
            request,
            "login.html",
            {"request": request, "site_name": SITE_NAME, "error": "Email hoặc mật khẩu không chính xác."},
            status_code=401,
        )

    request.session["admin_id"] = admin["id"]
    return RedirectResponse("/admin/", status_code=303)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    stats = await Database.pool.fetchrow(
        """
        SELECT
          COALESCE(SUM(file_size), 0) AS used_bytes,
          COUNT(*) AS total_files,
          COALESCE(MAX(file_size), 0) AS largest_file
        FROM files WHERE storage_target=$1
        """,
        STORAGE_TARGET,
    )

    cleanup = await get_setting("cleanup_enabled", "true")

    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "request": request,
            "site_name": SITE_NAME,
            "used_bytes": stats["used_bytes"],
            "total_files": stats["total_files"],
            "largest_file": stats["largest_file"],
            "cleanup_enabled": cleanup == "true",
        },
    )


@router.post("/settings/save")
async def save_settings(
    cleanup_enabled: bool = Form(False),
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    await set_setting("cleanup_enabled", "true" if cleanup_enabled else "false")
    return RedirectResponse("/admin/settings", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=303)


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    q: Optional[str] = None,
    auth=Depends(admin_required),
):
    if isinstance(auth, RedirectResponse):
        return auth

    stats = await Database.pool.fetchrow(
        """
        SELECT
          COUNT(*) AS total_files,
          COALESCE(SUM(downloads), 0) AS total_downloads,
          COUNT(*) FILTER (
            WHERE expires_at IS NULL OR expires_at > NOW()
          ) AS active_files
        FROM files WHERE storage_target=$1
        """,
        STORAGE_TARGET,
    )

    files = await Database.pool.fetch(
        """
        SELECT file_id, name, downloads, expires_at,
               (expires_at IS NOT NULL AND expires_at <= NOW()) AS expired
        FROM files
        WHERE LOWER(name) LIKE LOWER($1) AND storage_target=$2
        ORDER BY created_at DESC
        LIMIT 50
        """,
        f"%{q or ''}%",
        STORAGE_TARGET,
    )

    top_files = await Database.pool.fetch(
        """
        SELECT name, downloads
        FROM files WHERE storage_target=$1
        ORDER BY downloads DESC
        LIMIT 5
        """,
        STORAGE_TARGET,
    )

    recent_files = await Database.pool.fetch(
        """
        SELECT name, created_at
        FROM files WHERE storage_target=$1
        ORDER BY created_at DESC
        LIMIT 5
        """,
        STORAGE_TARGET,
    )

    expiring_files = await Database.pool.fetch(
        """
        SELECT name, expires_at
        FROM files
        WHERE storage_target=$1 AND expires_at IS NOT NULL
          AND expires_at > NOW()
        ORDER BY expires_at ASC
        LIMIT 5
        """,
        STORAGE_TARGET,
    )

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request,
            "site_name": SITE_NAME,
            "stats": stats,
            "files": files,
            "top_files": top_files,
            "recent_files": recent_files,
            "expiring_files": expiring_files,
            "query": q or "",
        },
    )


@router.post("/file/{file_id}/delete")
async def delete_file(file_id: str, auth=Depends(admin_required)):
    if isinstance(auth, RedirectResponse):
        return auth

    row = await Database.pool.fetchrow(
        "UPDATE files SET expires_at=NOW(), delete_pending=TRUE WHERE file_id=$1 AND storage_target=$2 RETURNING path",
        file_id,
        STORAGE_TARGET,
    )
    if row:
        try:
            await purge(file_id, row["path"])
        except Exception as exc:
            logging.exception("Admin deletion pending")
            raise HTTPException(503, "Đã vô hiệu hóa liên kết. Hệ thống sẽ tự thử xóa tệp trên kho lưu trữ lại sau.") from exc

    return RedirectResponse("/admin/", status_code=303)


@router.post("/file/{file_id}/disable")
async def disable_file(file_id: str, auth=Depends(admin_required)):
    if isinstance(auth, RedirectResponse):
        return auth

    await Database.pool.execute(
        "UPDATE files SET expires_at = NOW() WHERE file_id=$1 AND storage_target=$2",
        file_id,
        STORAGE_TARGET,
    )

    return RedirectResponse("/admin/", status_code=303)
