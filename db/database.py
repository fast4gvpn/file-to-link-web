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
import hashlib
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from config import AWS_ENDPOINT_URL, AWS_S3_BUCKET_NAME, DATABASE_URL, DB_BACKEND, STORAGE_BACKEND

DATETIME_COLUMNS = {"expires_at", "created_at", "started_at"}
BOOL_COLUMNS = {"expired", "delete_pending", "is_active"}

CREATE_FILES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0,
    file_size BIGINT,
    expires_at TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE files ADD COLUMN IF NOT EXISTS backend TEXT;
UPDATE files SET backend = CASE
    WHEN path ~ '^([0-9]+|u-[0-9a-fA-F]{32})/[0-9a-fA-F]{32}$' THEN 's3'
    WHEN strpos(path, '/') > 0 OR strpos(path, chr(92)) > 0 THEN 'local'
    ELSE 's3'
END WHERE backend IS NULL;
ALTER TABLE files ADD COLUMN IF NOT EXISTS delete_pending BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE files ADD COLUMN IF NOT EXISTS storage_target TEXT;
ALTER TABLE files ADD COLUMN IF NOT EXISTS owner_account_id INTEGER NULL;

CREATE TABLE IF NOT EXISTS pending_uploads (
    file_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    backend TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE pending_uploads ADD COLUMN IF NOT EXISTS storage_target TEXT;
ALTER TABLE pending_uploads ADD COLUMN IF NOT EXISTS multipart_id TEXT;

CREATE INDEX IF NOT EXISTS idx_files_expires
ON files (expires_at);
"""

CREATE_ADMINS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS admins (
    id SERIAL PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_TG_ACCOUNTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tg_accounts (
    id SERIAL PRIMARY KEY,
    phone TEXT NOT NULL,
    user_id BIGINT UNIQUE NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    first_name TEXT NOT NULL DEFAULT '',
    api_id INTEGER NOT NULL,
    api_hash TEXT NOT NULL,
    session_string TEXT NOT NULL,
    storage_chat_id TEXT NOT NULL DEFAULT 'me',
    storage_chat_title TEXT NOT NULL DEFAULT 'Tin nhắn đã lưu (Saved Messages)',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

CREATE_SETTINGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

INSERT_DEFAULT_SETTINGS_SQL = """
INSERT INTO settings (key, value) VALUES
  ('default_max_downloads', '0'),
  ('cleanup_enabled', 'true')
ON CONFLICT (key) DO NOTHING;
"""

SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    downloads INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    backend TEXT NOT NULL DEFAULT 'local',
    delete_pending INTEGER NOT NULL DEFAULT 0,
    storage_target TEXT NOT NULL,
    owner_account_id INTEGER NULL
);

CREATE TABLE IF NOT EXISTS pending_uploads (
    file_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    backend TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')),
    storage_target TEXT NOT NULL,
    multipart_id TEXT NULL
);

CREATE TABLE IF NOT EXISTS admins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS tg_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT NOT NULL,
    user_id INTEGER UNIQUE NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    first_name TEXT NOT NULL DEFAULT '',
    api_id INTEGER NOT NULL,
    api_hash TEXT NOT NULL,
    session_string TEXT NOT NULL,
    storage_chat_id TEXT NOT NULL DEFAULT 'me',
    storage_chat_title TEXT NOT NULL DEFAULT 'Tin nhắn đã lưu (Saved Messages)',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_expires ON files (expires_at);
CREATE INDEX IF NOT EXISTS idx_files_created ON files (created_at);

INSERT OR IGNORE INTO settings (key, value) VALUES
  ('default_max_downloads', '0'),
  ('cleanup_enabled', 'true'),
  ('storage_target', 'per-file');
"""


def storage_identity() -> str:
    if STORAGE_BACKEND == "telegram":
        return "telegram:mtproto"
    target = (
        str(Path("uploads").resolve())
        if STORAGE_BACKEND == "local"
        else f"{(AWS_ENDPOINT_URL or '').rstrip('/')}|{AWS_S3_BUCKET_NAME}"
    )
    return STORAGE_BACKEND + ":" + hashlib.sha256(target.encode()).hexdigest()


STORAGE_TARGET = storage_identity()


def _to_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _parse_iso_utc(val: Any) -> Any:
    if val is None or isinstance(val, datetime):
        return val
    if isinstance(val, str):
        text = val.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return val
    return val


def _convert_param(value: Any) -> Any:
    if isinstance(value, datetime):
        return _to_iso_utc(value)
    if isinstance(value, bool):
        return 1 if value else 0
    return value


def _translate_sql(query: str, args: tuple[Any, ...]) -> tuple[str, list[Any]]:
    sql = query
    sql = re.sub(
        r"NOW\(\)\s*-\s*INTERVAL\s*'1 day'",
        "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '-1 day')",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"\bNOW\(\)",
        "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(r"\bILIKE\b", "LIKE", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bFOR UPDATE\b", "", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bTRUE\b", "1", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bFALSE\b", "0", sql, flags=re.IGNORECASE)

    ordered_params: list[Any] = []

    def _replace_placeholder(match: re.Match) -> str:
        idx = int(match.group(1)) - 1
        ordered_params.append(_convert_param(args[idx]))
        return "?"

    sql = re.sub(r"\$(\d+)", _replace_placeholder, sql)
    return sql, ordered_params


def _convert_row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    data = dict(row)
    for k, v in list(data.items()):
        if k in DATETIME_COLUMNS:
            data[k] = _parse_iso_utc(v)
        elif k in BOOL_COLUMNS and v is not None:
            data[k] = bool(v)
    return data


class _SQLiteConnectionProxy:
    def __init__(self, pool: "SQLitePool"):
        self._pool = pool

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, query: str, *args):
        return await self._pool.execute(query, *args)

    async def fetch(self, query: str, *args):
        return await self._pool.fetch(query, *args)

    async def fetchrow(self, query: str, *args):
        return await self._pool.fetchrow(query, *args)

    async def fetchval(self, query: str, *args):
        return await self._pool.fetchval(query, *args)


class SQLitePool:
    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(SQLITE_SCHEMA_SQL)
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(files)").fetchall()}
        if "owner_account_id" not in cols:
            self._conn.execute("ALTER TABLE files ADD COLUMN owner_account_id INTEGER NULL")
        self._conn.commit()
        self._lock = asyncio.Lock()

    def _run_execute(self, sql: str, params: list[Any]) -> str:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        rc = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else "OK"
        if head in {"INSERT", "WITH"}:
            return f"INSERT 0 {rc}"
        return f"{head} {rc}"

    def _run_fetch(self, sql: str, params: list[Any]) -> list[dict[str, Any]]:
        cur = self._conn.execute(sql, params)
        rows = cur.fetchall()
        if cur.description is None or sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "WITH")):
            self._conn.commit()
        return [_convert_row(r) for r in rows]  # type: ignore[misc]

    def _run_fetchrow(self, sql: str, params: list[Any]) -> Optional[dict[str, Any]]:
        cur = self._conn.execute(sql, params)
        row = cur.fetchone()
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "WITH")):
            self._conn.commit()
        return _convert_row(row)

    async def execute(self, query: str, *args) -> str:
        sql, params = _translate_sql(query, args)
        async with self._lock:
            return await asyncio.to_thread(self._run_execute, sql, params)

    async def fetch(self, query: str, *args) -> list[dict[str, Any]]:
        sql, params = _translate_sql(query, args)
        async with self._lock:
            return await asyncio.to_thread(self._run_fetch, sql, params)

    async def fetchrow(self, query: str, *args) -> Optional[dict[str, Any]]:
        sql, params = _translate_sql(query, args)
        async with self._lock:
            return await asyncio.to_thread(self._run_fetchrow, sql, params)

    async def fetchval(self, query: str, *args) -> Any:
        row = await self.fetchrow(query, *args)
        if not row:
            return None
        return next(iter(row.values()))

    @asynccontextmanager
    async def acquire(self):
        yield _SQLiteConnectionProxy(self)

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._conn.close)


async def migrate_storage(conn):
    previous = await conn.fetchval("SELECT value FROM settings WHERE key='storage_target' FOR UPDATE")
    if previous == "per-file":
        return
    legacy = previous or STORAGE_TARGET
    for query in (
        "UPDATE files SET storage_target=$1 WHERE storage_target IS NULL AND backend=$2",
        "UPDATE pending_uploads SET storage_target=$1 WHERE storage_target IS NULL AND backend=$2",
    ):
        await conn.execute(query, legacy, legacy.partition(":")[0])
    await conn.execute(
        """INSERT INTO settings (key, value) VALUES ('storage_target', 'per-file')
           ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"""
    )


def _sanitize_postgres_dsn(dsn: str) -> tuple[str, Optional[str]]:
    """Strip unsupported query params (e.g. Neon's channel_binding) for asyncpg."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(dsn)
    ssl_mode = None
    kept = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        kl = k.lower()
        if kl == "channel_binding":
            continue
        if kl == "sslmode":
            ssl_mode = v.lower()
            continue
        kept.append((k, v))
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
    return clean, ssl_mode


class Database:
    pool: Any = None
    active_backend: str = DB_BACKEND

    @classmethod
    def _sqlite_fallback_path(cls) -> Path:
        raw_path = DATABASE_URL
        if raw_path.startswith("sqlite:///"):
            raw_path = raw_path[len("sqlite:///") :]
        elif raw_path.startswith("sqlite://"):
            raw_path = raw_path[len("sqlite://") :]
        elif raw_path.startswith(("postgresql://", "postgres://")):
            raw_path = "/app/data/filelink.db" if Path("/app/data").exists() else "data/filelink.db"
        return Path(raw_path).resolve()

    @classmethod
    async def connect(cls):
        is_placeholder = any(
            marker in DATABASE_URL
            for marker in ("ep-xxx.aws.neon.tech", "user:password@")
        )
        if DB_BACKEND == "postgres" and not is_placeholder:
            try:
                import asyncpg

                clean_dsn, ssl_mode = _sanitize_postgres_dsn(DATABASE_URL)
                connect_kwargs: dict[str, Any] = {
                    "min_size": 1,
                    "max_size": 10,
                    "command_timeout": 60,
                    "server_settings": {"timezone": "UTC"},
                }
                if ssl_mode in {"require", "verify-ca", "verify-full"}:
                    connect_kwargs["ssl"] = "require"

                cls.pool = await asyncpg.create_pool(clean_dsn, **connect_kwargs)
                await cls._init_postgres_schema()
                cls.active_backend = "postgres"
                print("PostgreSQL connected & schema ensured")
                return
            except Exception as exc:
                print(
                    f"WARNING: Could not connect to PostgreSQL ({exc}). "
                    "Falling back to local SQLite so TeleDrive stays online. "
                    "Check DATABASE_URL in your environment variables."
                )

        if is_placeholder:
            print(
                "WARNING: DATABASE_URL is still using an example placeholder (ep-xxx / user:password). "
                "Falling back to local SQLite. Replace DATABASE_URL with your real Neon PostgreSQL URL."
            )

        db_path = cls._sqlite_fallback_path()
        cls.pool = SQLitePool(db_path)
        cls.active_backend = "sqlite"
        print(f"SQLite connected & schema ensured ({db_path})")

    @classmethod
    async def _init_postgres_schema(cls):
        async with cls.pool.acquire() as conn, conn.transaction():
            await conn.execute(CREATE_FILES_TABLE_SQL)
            await conn.execute(CREATE_ADMINS_TABLE_SQL)
            await conn.execute(CREATE_TG_ACCOUNTS_TABLE_SQL)
            await conn.execute(CREATE_SETTINGS_TABLE_SQL)
            await conn.execute(INSERT_DEFAULT_SETTINGS_SQL)
            await migrate_storage(conn)

    @classmethod
    async def close(cls):
        if cls.pool:
            await cls.pool.close()
            cls.pool = None
            print("Database connection closed")
