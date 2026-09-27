import asyncio
import base64
import hmac
import secrets
from collections.abc import Awaitable
from hashlib import sha256
from typing import Any, cast

import orjson
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from redis.asyncio import Redis

from music_bot.models import Track

_TRACKS_ADAPTER = TypeAdapter(list[Track])


class SearchSession(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    user_id: int
    tracks: list[Track]


class ResultStore:
    def __init__(self, redis: Redis, ttl_seconds: int = 300) -> None:
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def save_message(
        self, user_id: int, chat_id: int, message_id: int, tracks: list[Track], secret: str
    ) -> tuple[str, list[Track]]:
        identity = f"{user_id}:{chat_id}:{message_id}".encode()
        digest = hmac.digest(secret.encode(), identity, "sha256")
        token = base64.urlsafe_b64encode(digest[:9]).decode()
        session = SearchSession(user_id=user_id, tracks=tracks)
        created = await cast(
            Awaitable[bool | None],
            self._redis.set(
                f"result:{token}",
                orjson.dumps(session.model_dump(mode="json")),
                ex=self._ttl_seconds,
                nx=True,
            ),
        )
        if created:
            return token, tracks
        stored: Any = await self._redis.get(f"result:{token}")
        if stored is None:
            raise RuntimeError("result session expired during replay")
        existing = SearchSession.model_validate_json(stored)
        if existing.user_id != user_id:
            raise RuntimeError("result session owner mismatch")
        return token, existing.tracks

    async def get(self, token: str, index: int, user_id: int) -> Track | None:
        if not 0 <= index < 10:
            return None
        data: Any = await self._redis.get(f"result:{token}")
        if data is None:
            return None
        try:
            session = SearchSession.model_validate_json(data)
        except ValidationError:
            return None
        if session.user_id != user_id or index >= len(session.tracks):
            return None
        return session.tracks[index]


class SearchCache:
    def __init__(
        self,
        redis: Redis,
        ttl_seconds: int = 60,
        lock_redis: Redis | None = None,
        fill_ttl_seconds: int = 10,
    ) -> None:
        self._redis = redis
        self._lock_redis = lock_redis if lock_redis is not None else redis
        self._ttl_seconds = ttl_seconds
        self._fill_ttl_seconds = fill_ttl_seconds

    @staticmethod
    def _key(query: str, limit: int) -> str:
        digest = sha256(query.casefold().encode()).hexdigest()
        return f"search:v1:{limit}:{digest}"

    async def get(self, query: str, limit: int) -> list[Track] | None:
        data: Any = await self._redis.get(self._key(query, limit))
        if data is None:
            return None
        try:
            return _TRACKS_ADAPTER.validate_json(data)
        except ValidationError:
            return None

    async def set(self, query: str, limit: int, tracks: list[Track]) -> None:
        await self._redis.set(
            self._key(query, limit),
            orjson.dumps([track.model_dump(mode="json") for track in tracks]),
            ex=self._ttl_seconds if tracks else 15,
        )

    async def acquire_fill(self, query: str, limit: int) -> str | None:
        token = secrets.token_urlsafe(16)
        acquired = await cast(
            Awaitable[bool | None],
            self._lock_redis.set(
                f"fill:{self._key(query, limit)}", token, ex=self._fill_ttl_seconds, nx=True
            ),
        )
        return token if acquired else None

    async def release_fill(self, query: str, limit: int, token: str) -> None:
        await cast(
            Awaitable[int],
            self._lock_redis.eval(
                "if redis.call('GET', KEYS[1]) == ARGV[1] then "
                "return redis.call('DEL', KEYS[1]) end return 0",
                1,
                f"fill:{self._key(query, limit)}",
                token,
            ),
        )

    async def wait_for_fill(self, query: str, limit: int, seconds: float) -> list[Track] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while loop.time() < deadline:
            await asyncio.sleep(0.1)
            tracks = await self.get(query, limit)
            if tracks is not None:
                return tracks
            if not await self._lock_redis.exists(f"fill:{self._key(query, limit)}"):
                return None
        return None


_TOKEN_BUCKET = """
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + tonumber(now_parts[2]) / 1000
local reserved = ARGV[1] == 'reserve'
local count = #KEYS
local offset = 0
if reserved then
    count = count - 1
    offset = 1
    if redis.call('EXISTS', KEYS[#KEYS]) == 1 then
        return 2
    end
end
local balances = {}
for i = 1, count do
    local capacity = tonumber(ARGV[(i - 1) * 2 + 1 + offset])
    local period = tonumber(ARGV[(i - 1) * 2 + 2 + offset])
    local old = redis.call('HMGET', KEYS[i], 'tokens', 'updated')
    local tokens = capacity
    if old[1] then
        tokens = math.min(capacity, tonumber(old[1]) + (now - tonumber(old[2])) * capacity / period)
    end
    if tokens < 1 then
        return 0
    end
    balances[i] = tokens - 1
end
for i = 1, count do
    local period = tonumber(ARGV[(i - 1) * 2 + 2 + offset])
    redis.call('HSET', KEYS[i], 'tokens', balances[i], 'updated', now)
    redis.call('PEXPIRE', KEYS[i], period)
end
if reserved then
    redis.call('SET', KEYS[#KEYS], '1', 'EX', 300)
end
return 1
"""

_RELEASE_DOWNLOAD = """
if redis.call('DEL', KEYS[4]) == 0 then return 0 end
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + tonumber(now_parts[2]) / 1000
for i = 1, 3 do
    local capacity = tonumber(ARGV[(i - 1) * 2 + 1])
    local period = tonumber(ARGV[(i - 1) * 2 + 2])
    local old = redis.call('HMGET', KEYS[i], 'tokens', 'updated')
    local tokens = capacity
    if old[1] then
        tokens = math.min(capacity, tonumber(old[1]) + (now - tonumber(old[2])) * capacity / period)
    end
    redis.call('HSET', KEYS[i], 'tokens', math.min(capacity, tokens + 1), 'updated', now)
    redis.call('PEXPIRE', KEYS[i], period)
end
return 1
"""


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def allow_message(self, user_id: int) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(_TOKEN_BUCKET, 1, f"rate:message:{user_id}", 6, 10_000),
        )
        return allowed == 1

    async def allow_search(self, user_id: int) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(
                _TOKEN_BUCKET,
                2,
                f"rate:search:short:{user_id}",
                f"rate:search:hour:{user_id}",
                3,
                10_000,
                30,
                3_600_000,
            ),
        )
        return allowed == 1

    async def allow_callback(self, user_id: int) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(
                _TOKEN_BUCKET,
                1,
                f"rate:callback:{user_id}",
                10,
                10_000,
            ),
        )
        return allowed == 1

    @staticmethod
    def _download_keys(user_id: int) -> tuple[str, str, str]:
        return (
            f"rate:download:short:{user_id}",
            f"rate:download:hour:{user_id}",
            "rate:download:global",
        )

    async def reserve_download(self, user_id: int, request_key: str) -> int:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(
                _TOKEN_BUCKET,
                4,
                *self._download_keys(user_id),
                f"rate:download:reservation:{request_key}",
                "reserve",
                2,
                60_000,
                5,
                3_600_000,
                20,
                1_000,
            ),
        )
        return allowed

    async def release_download(self, user_id: int, request_key: str) -> None:
        await cast(
            Awaitable[int],
            self._redis.eval(
                _RELEASE_DOWNLOAD,
                4,
                *self._download_keys(user_id),
                f"rate:download:reservation:{request_key}",
                2,
                60_000,
                5,
                3_600_000,
                20,
                1_000,
            ),
        )

    async def allow_itunes_search(self) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(_TOKEN_BUCKET, 1, "rate:itunes:global", 1, 4_000),
        )
        return allowed == 1

    async def allow_direct_lookup(self, user_id: int) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(
                _TOKEN_BUCKET,
                2,
                f"rate:direct:user:{user_id}",
                "rate:direct:global",
                3,
                10_000,
                20,
                1_000,
            ),
        )
        return allowed == 1

    async def allow_upstream_search(self, per_second: int) -> bool:
        allowed = await cast(
            Awaitable[int],
            self._redis.eval(
                _TOKEN_BUCKET,
                1,
                "rate:upstream:global",
                per_second,
                1_000,
            ),
        )
        return allowed == 1
