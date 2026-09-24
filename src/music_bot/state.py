import secrets
from collections.abc import Awaitable
from typing import Any, cast

import orjson
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis

from music_bot.models import Track


class SearchSession(BaseModel):
    user_id: int
    tracks: list[Track]


class ResultStore:
    def __init__(self, redis: Redis, ttl_seconds: int = 300) -> None:
        self._redis = redis
        self._ttl_seconds = ttl_seconds

    async def save(self, user_id: int, tracks: list[Track]) -> str:
        token = secrets.token_urlsafe(9)
        session = SearchSession(user_id=user_id, tracks=tracks)
        await self._redis.set(
            f"result:{token}",
            orjson.dumps(session.model_dump(mode="json")),
            ex=self._ttl_seconds,
        )
        return token

    async def get(self, token: str, index: int, user_id: int) -> Track | None:
        if not 0 <= index < 10:
            return None
        data: Any = await self._redis.get(f"result:{token}")
        if data is None:
            return None
        try:
            session = SearchSession.model_validate(orjson.loads(data))
        except ValidationError, orjson.JSONDecodeError:
            return None
        if session.user_id != user_id or index >= len(session.tracks):
            return None
        return session.tracks[index]


_TOKEN_BUCKET = """
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + tonumber(now_parts[2]) / 1000
local balances = {}
for i = 1, #KEYS do
    local capacity = tonumber(ARGV[(i - 1) * 2 + 1])
    local period = tonumber(ARGV[(i - 1) * 2 + 2])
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
for i = 1, #KEYS do
    local period = tonumber(ARGV[(i - 1) * 2 + 2])
    redis.call('HSET', KEYS[i], 'tokens', balances[i], 'updated', now)
    redis.call('PEXPIRE', KEYS[i], period)
end
return 1
"""


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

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
