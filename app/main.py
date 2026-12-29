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
from contextlib import AsyncExitStack, asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import Response

from admin.bootstrap import bootstrap_admin
from admin.routes import router as admin_router
from api.routes import router as file_router
from app.remote_sync import remote_manager
from app.state import cleanup_expired_files
from app.tg_storage import tg_drive
from cache.redis import redis_client
from config import (
    ADMIN_ENABLED,
    BASE_URL,
    DB_BACKEND,
    REDIS_BACKEND,
    SESSION_SECRET,
    SITE_NAME,
    STORAGE_BACKEND,
    TELEGRAM_ENABLED,
)
from db.database import Database

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "admin", "templates"))
logger = logging.getLogger("uvicorn.error")


class CachedStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        response: Response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=3600"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        stack.push_async_callback(redis_client.aclose)
        await redis_client.ping()
        stack.push_async_callback(Database.close)
        await Database.connect()
        stack.push_async_callback(tg_drive.close_all)
        stack.push_async_callback(remote_manager.shutdown)

        if ADMIN_ENABLED:
            await bootstrap_admin()

        if TELEGRAM_ENABLED:
            from bot.bot import create_bot

            tg_client = await create_bot()
            await tg_client.start()
            stack.push_async_callback(tg_client.stop)
            stack.push_async_callback(tg_client.uploads.close)
            workers = tg_client.dispatcher.handler_worker_tasks
            if not any(not task.done() for task in workers):
                raise RuntimeError("No active Telegram update workers")
            logger.info(
                "Telegram Bot @%s ready", tg_client.me.username
            )
        else:
            logger.info(
                "%s started (storage=%s, db=%s, cache=%s).",
                SITE_NAME,
                STORAGE_BACKEND,
                DB_BACKEND,
                REDIS_BACKEND,
            )

        cleanup = asyncio.create_task(cleanup_expired_files())
        auto_sync = asyncio.create_task(remote_manager.auto_sync_loop(BASE_URL))
        try:
            yield
        finally:
            cleanup.cancel()
            auto_sync.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
            with suppress(asyncio.CancelledError):
                await auto_sync


app = FastAPI(title=SITE_NAME, lifespan=lifespan)

# Always enable SessionMiddleware with 30-day persistent cookie
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    max_age=30 * 24 * 3600,
    same_site="lax",
    https_only=BASE_URL.startswith("https://")
    and not BASE_URL.startswith(("http://localhost", "http://127.0.0.1")),
)

app.include_router(file_router)
if ADMIN_ENABLED:
    app.include_router(admin_router)


@app.get("/health")
async def health():
    acc = await tg_drive.get_account_row()
    return {
        "status": "ok",
        "site": SITE_NAME,
        "storage": STORAGE_BACKEND,
        "telegram_logged_in": bool(acc),
        "database": Database.active_backend,
        "cache": REDIS_BACKEND,
    }


app.mount(
    "/static",
    CachedStaticFiles(directory=os.path.join(BASE_DIR, "static")),
    name="static",
)


@app.exception_handler(HTTPException)
async def custom_http_exception_handler(
    request: Request,
    exc: HTTPException,
):
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {"detail": exc.detail},
            status_code=exc.status_code,
            headers=exc.headers,
        )

    from admin.settings_store import get_site_config

    try:
        site_cfg = await get_site_config()
    except Exception:
        site_cfg = {"site_name": SITE_NAME, "accent_color": "sky"}

    context = {
        "request": request,
        "site_name": site_cfg["site_name"],
        "accent_color": site_cfg["accent_color"],
        "is_admin": bool(request.session.get("admin_id")) if "session" in request.scope else False,
        "title": "Đã xảy ra lỗi",
        "message": exc.detail,
        "hint": None,
        "back_url": "/",
    }

    if exc.status_code == 404:
        context.update(
            title="Không tìm thấy tệp",
            message="Liên kết tải xuống này không hợp lệ hoặc không còn tồn tại.",
            hint="Tệp có thể đã hết hạn hoặc đã bị chủ sở hữu xóa.",
        )
    elif exc.status_code == 403:
        context.update(
            title="Truy cập bị từ chối",
            message="Bạn không có quyền truy cập vào tài nguyên này.",
        )
    elif exc.status_code == 413:
        context.update(
            title="Tệp quá lớn",
            message=exc.detail,
        )

    return templates.TemplateResponse(
        request,
        "error.html",
        context,
        status_code=exc.status_code,
        headers=exc.headers,
    )
