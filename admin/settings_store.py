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

from config import SITE_NAME
from db.database import Database

VALID_ACCENTS = {"sky", "indigo", "emerald", "amber", "rose"}


async def get_setting(key: str, default: str) -> str:
    row = await Database.pool.fetchrow(
        "SELECT value FROM settings WHERE key=$1",
        key,
    )
    return row["value"] if row else default


async def set_setting(key: str, value: str):
    await Database.pool.execute(
        """
        INSERT INTO settings (key, value)
        VALUES ($1, $2)
        ON CONFLICT (key)
        DO UPDATE SET value = EXCLUDED.value
        """,
        key,
        value,
    )


async def get_site_config() -> dict:
    rows = await Database.pool.fetch(
        """
        SELECT key, value FROM settings
        WHERE key IN ('site_name', 'site_tagline', 'accent_color', 'allow_user_upload', 'allow_user_tg_login', 'cleanup_enabled')
        """
    )
    raw = {r["key"]: r["value"] for r in rows}
    accent = raw.get("accent_color", "sky")
    if accent not in VALID_ACCENTS:
        accent = "sky"
    return {
        "site_name": (raw.get("site_name") or SITE_NAME or "TeleDrive").strip(),
        "site_tagline": (
            raw.get("site_tagline")
            or "Kho lưu trữ đám mây không giới hạn qua Telegram — tải siêu tốc, tự động nối lại khi mất mạng."
        ).strip(),
        "accent_color": accent,
        "allow_user_upload": raw.get("allow_user_upload", "true") == "true",
        "allow_user_tg_login": raw.get("allow_user_tg_login", "true") == "true",
        "cleanup_enabled": raw.get("cleanup_enabled", "true") == "true",
    }
