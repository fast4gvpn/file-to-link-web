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

import logging
import os
import secrets
from typing import Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv(encoding="utf-8-sig")


def str2bool(v) -> bool:
    return str(v).lower() in ("1", "true", "yes", "on")


def env_int(name: str, default=None):
    try:
        value = os.getenv(name)
        return int(value) if value not in (None, "") else default
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc


def require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def normalize_base_url(value: Optional[str]) -> str:
    if not value:
        return "http://127.0.0.1:8000"
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return f"https://{value}"


_RAW_API_ID = (os.getenv("API_ID") or "").strip()
_RAW_API_HASH = (os.getenv("API_HASH") or "").strip()
_RAW_BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()

_PLACEHOLDER_HASHES = {"", "your_api_hash", "changeme"}
_PLACEHOLDER_TOKENS = {"", "your_bot_token", "changeme"}

API_ID: Optional[int] = int(_RAW_API_ID) if (_RAW_API_ID.isdigit() and _RAW_API_ID != "123456") else None
API_HASH: Optional[str] = None if _RAW_API_HASH.lower() in _PLACEHOLDER_HASHES else _RAW_API_HASH
BOT_TOKEN: Optional[str] = None if _RAW_BOT_TOKEN.lower() in _PLACEHOLDER_TOKENS else _RAW_BOT_TOKEN

TELEGRAM_ENABLED: bool = bool(API_ID and API_HASH and BOT_TOKEN)

_RAW_SITE_NAME = (os.getenv("SITE_NAME") or "").strip()
SITE_NAME = (
    "TeleDrive"
    if not _RAW_SITE_NAME or _RAW_SITE_NAME in {"File to Link", "Telegram File Link"}
    else _RAW_SITE_NAME
)
WEB_UPLOAD_ENABLED = str2bool(os.getenv("WEB_UPLOAD_ENABLED", "true"))
REQUIRE_TG_LOGIN = str2bool(os.getenv("REQUIRE_TG_LOGIN", "true"))

BASE_URL = normalize_base_url(
    os.getenv("BASE_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or os.getenv("RAILWAY_PUBLIC_DOMAIN")
    or os.getenv("KOYEB_PUBLIC_DOMAIN")
).rstrip("/")

DATABASE_URL = (os.getenv("DATABASE_URL") or "sqlite:///data/filelink.db").strip()
DB_BACKEND = "postgres" if DATABASE_URL.startswith(("postgresql://", "postgres://")) else "sqlite"

REDIS_URL = (os.getenv("REDIS_URL") or "").strip()
REDIS_BACKEND = "redis" if REDIS_URL.startswith(("redis://", "rediss://", "unix://")) else "memory"

GLOBAL_RATE_LIMIT_REQUESTS = env_int("GLOBAL_RATE_LIMIT_REQUESTS", 300)
GLOBAL_RATE_LIMIT_WINDOW = env_int("GLOBAL_RATE_LIMIT_WINDOW", 10)

_ALLOWED_RAW = (os.getenv("ALLOWED_USER_IDS") or "").strip()
ALLOWED_USER_IDS = (
    [int(x.strip()) for x in _ALLOWED_RAW.split(",") if x.strip()]
    if _ALLOWED_RAW
    else None
)

ADMIN_ENABLED = str2bool(os.getenv("ADMIN_ENABLED", "true"))

ENFORCE_MAX_FILE_MB = str2bool(os.getenv("ENFORCE_MAX_FILE_MB", "false"))
_RAW_MAX_FILE_MB = env_int("MAX_FILE_MB", 0)
MAX_FILE_MB: Optional[int] = (
    _RAW_MAX_FILE_MB if (ENFORCE_MAX_FILE_MB and _RAW_MAX_FILE_MB and _RAW_MAX_FILE_MB > 0) else None
)

MAX_CONCURRENT_TRANSFERS = env_int("MAX_CONCURRENT_TRANSFERS", 5)
MAX_PENDING_UPLOADS = env_int("MAX_PENDING_UPLOADS", 20)
MIN_FREE_DISK_MB = env_int("MIN_FREE_DISK_MB", 0)

# Default to telegram cloud storage when logged in; supports telegram | local | s3
STORAGE_BACKEND = (os.getenv("STORAGE_BACKEND") or "telegram").strip().lower()

AWS_ENDPOINT_URL = os.getenv("AWS_ENDPOINT_URL") or None
AWS_S3_BUCKET_NAME = os.getenv("AWS_S3_BUCKET_NAME")
AWS_DEFAULT_REGION = os.getenv("AWS_DEFAULT_REGION") or "auto"
AWS_S3_ADDRESSING_STYLE = os.getenv("AWS_S3_ADDRESSING_STYLE") or "auto"

if STORAGE_BACKEND not in {"telegram", "local", "s3"}:
    raise RuntimeError("STORAGE_BACKEND must be telegram, local, or s3")
if STORAGE_BACKEND == "s3":
    bucket = require("AWS_S3_BUCKET_NAME")
    if AWS_S3_ADDRESSING_STYLE not in {"auto", "virtual", "path"}:
        raise RuntimeError("AWS_S3_ADDRESSING_STYLE must be auto, virtual or path")
    if AWS_ENDPOINT_URL and AWS_S3_ADDRESSING_STYLE == "auto":
        host = (urlsplit(AWS_ENDPOINT_URL).hostname or "").rstrip(".")
        aws = host.startswith(("s3.", "s3-")) and host.endswith((".amazonaws.com", ".amazonaws.com.cn"))
        virtual = aws or host.endswith((".storageapi.dev", ".r2.cloudflarestorage.com", ".digitaloceanspaces.com"))
        AWS_S3_ADDRESSING_STYLE = "virtual" if virtual and "." not in bucket else "path"
if MAX_CONCURRENT_TRANSFERS < 1 or GLOBAL_RATE_LIMIT_WINDOW < 1:
    raise RuntimeError("Transfer count and rate limit window must be positive")
if min(MAX_PENDING_UPLOADS, MIN_FREE_DISK_MB, GLOBAL_RATE_LIMIT_REQUESTS) < 0:
    raise RuntimeError("Queue capacity, disk reserve and request limits cannot be negative")


def session_key(value: Optional[str]) -> str:
    if value and len(value.strip()) >= 32 and value.strip() != "change-this-to-a-long-random-string":
        return value.strip()
    logging.warning(
        "Using a temporary admin session key. Set a random SESSION_SECRET of at least "
        "32 characters to keep sessions valid across restarts."
    )
    return secrets.token_urlsafe(32)


SESSION_SECRET = session_key(os.getenv("SESSION_SECRET"))
