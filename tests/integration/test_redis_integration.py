import asyncio
import os

import pytest
from redis.asyncio import Redis

from music_bot.state import RateLimiter

pytestmark = pytest.mark.integration


async def test_redis_token_bucket_is_atomic_across_clients() -> None:
    url = os.environ["TEST_REDIS_URL"]
    redis = Redis.from_url(url)
    other = Redis.from_url(url)
    try:
        await redis.delete("rate:upstream:global")
        first = RateLimiter(redis)
        second = RateLimiter(other)

        allowed = await asyncio.gather(
            first.allow_upstream_search(2),
            second.allow_upstream_search(2),
            first.allow_upstream_search(2),
        )

        assert sum(allowed) == 2
    finally:
        await redis.delete("rate:upstream:global")
        await redis.aclose()
        await other.aclose()
