"""
infrastructure/cache/redis.py
------------------------------
Async Redis client with distributed lock primitives and graceful offline handling.
"""
from __future__ import annotations

import asyncio
import time
import uuid
import redis.asyncio as redis
import structlog
from core.config import settings

logger = structlog.get_logger(__name__)


class RedisClient:
    """Thin async Redis wrapper exposing get/set and atomic distributed lock operations."""

    def __init__(self) -> None:
        self.client = redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        self._fallback_locks: dict[str, tuple[str, float]] = {}
        self._fallback_guard = asyncio.Lock()

    async def get(self, key: str) -> str | None:
        try:
            return await self.client.get(key)
        except Exception as exc:
            logger.debug("redis_get_failed", key=key, error=str(exc))
            return None

    async def set(self, key: str, value: str, expire: int = 300) -> None:
        try:
            await self.client.set(key, value, ex=expire)
        except Exception as exc:
            logger.debug("redis_set_failed", key=key, error=str(exc))

    async def incr(self, key: str) -> int:
        try:
            return await self.client.incr(key)
        except Exception:
            return 1

    async def delete(self, *keys: str) -> int:
        try:
            return await self.client.delete(*keys)
        except Exception:
            return 0

    async def acquire_lock(self, lock_key: str, expire: int = 10) -> str | None:
        """
        Acquires an atomic distributed lock. Returns a unique token if successful, else None.
        If Redis is unreachable, falls back to a process-level mutual exclusion lock so concurrent
        callers for the same lock_key do not both succeed simultaneously.
        """
        token = str(uuid.uuid4())
        try:
            acquired = await self.client.set(lock_key, token, nx=True, ex=expire)
            return token if acquired else None
        except Exception as exc:
            logger.debug("redis_lock_fallback", key=lock_key, error=str(exc))
            async with self._fallback_guard:
                now = time.monotonic()
                # Prune expired locks
                expired = [k for k, (_, exp) in self._fallback_locks.items() if exp <= now]
                for k in expired:
                    del self._fallback_locks[k]

                if lock_key in self._fallback_locks:
                    _, exp = self._fallback_locks[lock_key]
                    if exp > now:
                        return None

                self._fallback_locks[lock_key] = (token, now + expire)
                return token

    async def release_lock(self, lock_key: str, token: str) -> None:
        """Safely releases the lock only if the token matches (Lua CAS script or process-level fallback)."""
        async with self._fallback_guard:
            if lock_key in self._fallback_locks:
                held_token, _ = self._fallback_locks[lock_key]
                if held_token == token:
                    del self._fallback_locks[lock_key]
        try:
            lua_script = """
            if redis.call("get", KEYS[1]) == ARGV[1] then
                return redis.call("del", KEYS[1])
            else
                return 0
            end
            """
            await self.client.eval(lua_script, 1, lock_key, token)
        except Exception:
            pass


redis_client = RedisClient()
