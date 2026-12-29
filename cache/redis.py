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
import time
from typing import Any, Optional

from config import REDIS_BACKEND, REDIS_URL


class MemoryRedis:
    """In-memory async Redis-compatible fallback for standalone local/web runs."""

    def __init__(self):
        self._store: dict[str, tuple[Any, Optional[float]]] = {}
        self._lock = asyncio.Lock()

    def _prune(self, key: str) -> None:
        item = self._store.get(key)
        if item is not None and item[1] is not None and time.monotonic() >= item[1]:
            del self._store[key]

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        async with self._lock:
            self._store.clear()

    async def get(self, key: str) -> Optional[str]:
        async with self._lock:
            self._prune(key)
            item = self._store.get(key)
            return None if item is None else str(item[0])

    async def set(self, key: str, value: Any, nx: bool = False, ex: Optional[int] = None) -> bool:
        async with self._lock:
            self._prune(key)
            if nx and key in self._store:
                return False
            expires_at = (time.monotonic() + ex) if ex is not None else None
            self._store[key] = (value, expires_at)
            return True

    async def delete(self, *keys: str) -> int:
        async with self._lock:
            removed = 0
            for key in keys:
                if key in self._store:
                    del self._store[key]
                    removed += 1
            return removed

    async def incr_with_window(self, key: str, window: int) -> int:
        async with self._lock:
            now = time.monotonic()
            self._prune(key)
            item = self._store.get(key)
            if item is None:
                self._store[key] = (1, now + window)
                return 1
            count = int(item[0]) + 1
            self._store[key] = (count, item[1])
            return count


if REDIS_BACKEND == "redis":
    from redis.asyncio import Redis

    redis_client = Redis.from_url(
        REDIS_URL, decode_responses=True, socket_connect_timeout=5, socket_timeout=5
    )
else:
    redis_client = MemoryRedis()


async def limited(key: str, limit: int, window: int) -> bool:
    if limit <= 0:
        return False
    if isinstance(redis_client, MemoryRedis):
        count = await redis_client.incr_with_window(key, window)
        return count > limit
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, window, nx=True)
        count, _ = await pipe.execute()
    return count > limit
