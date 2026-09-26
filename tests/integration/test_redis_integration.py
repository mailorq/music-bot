import asyncio
import os
import uuid

import pytest
from redis.asyncio import Redis

from music_bot.models import Provider, Track
from music_bot.state import RateLimiter, SearchCache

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


async def test_cache_fill_has_single_owner_and_waiters_read_result() -> None:
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
    cache = SearchCache(redis)
    query = uuid.uuid4().hex
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://open.spotify.com/track/sample",
    )
    try:
        token = await cache.acquire_fill(query, 5)
        assert token is not None
        assert await cache.acquire_fill(query, 5) is None
        waiter = asyncio.create_task(cache.wait_for_fill(query, 5, 1))
        await cache.set(query, 5, [track])
        assert await waiter == [track]
        await cache.release_fill(query, 5, token)
        assert await cache.acquire_fill(query, 5) is not None
    finally:
        await redis.delete(cache._key(query, 5), f"fill:{cache._key(query, 5)}")
        await redis.aclose()
