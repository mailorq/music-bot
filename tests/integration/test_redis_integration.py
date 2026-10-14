import asyncio
import os
import uuid

import pytest
from redis.asyncio import Redis

from music_bot.models import Provider, Track
from music_bot.storage.redis import RateLimiter, SearchCache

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


async def test_itunes_global_bucket_allows_one_concurrent_search() -> None:
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
    other = Redis.from_url(os.environ["TEST_REDIS_URL"])
    try:
        await redis.delete("rate:itunes:global")
        first = RateLimiter(redis)
        second = RateLimiter(other)

        allowed = await asyncio.gather(
            first.allow_itunes_search(),
            second.allow_itunes_search(),
            first.allow_itunes_search(),
        )

        assert sum(allowed) == 1
        remaining = await redis.pttl("rate:itunes:global")
        assert 0 < remaining <= 4_000
    finally:
        await redis.delete("rate:itunes:global")
        await redis.aclose()
        await other.aclose()


async def test_direct_metadata_bucket_is_atomic_across_clients() -> None:
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
    other = Redis.from_url(os.environ["TEST_REDIS_URL"])
    user_id = uuid.uuid4().int % 10**12
    keys = [f"rate:direct:user:{user_id}", "rate:direct:global"]
    try:
        await redis.delete(*keys)
        first = RateLimiter(redis)
        second = RateLimiter(other)
        allowed = await asyncio.gather(
            *(
                first.allow_direct_lookup(user_id)
                if index % 2
                else second.allow_direct_lookup(user_id)
                for index in range(8)
            )
        )
        assert sum(allowed) == 3
        assert await redis.pttl(keys[0]) > 0
    finally:
        await redis.delete(*keys)
        await redis.aclose()
        await other.aclose()


async def test_cache_fill_has_single_owner_and_waiters_read_result() -> None:
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
    cache = SearchCache(redis)
    query = uuid.uuid4().hex
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        duration_seconds=259,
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


async def test_download_reservation_is_idempotent_and_refundable() -> None:
    redis = Redis.from_url(os.environ["TEST_REDIS_URL"])
    other = Redis.from_url(os.environ["TEST_REDIS_URL"])
    user_id = uuid.uuid4().int % 10**12
    request_key = uuid.uuid4().hex
    second_key = uuid.uuid4().hex
    limiter = RateLimiter(redis)
    peer = RateLimiter(other)
    keys = [
        f"rate:download:short:{user_id}",
        f"rate:download:hour:{user_id}",
        "rate:download:global",
        f"rate:download:reservation:{request_key}",
        f"rate:download:reservation:{second_key}",
    ]
    try:
        await redis.delete(*keys)
        results = await asyncio.gather(
            limiter.reserve_download(user_id, request_key),
            peer.reserve_download(user_id, request_key),
        )
        assert sorted(results) == [1, 2]
        assert await limiter.reserve_download(user_id, second_key) == 1
        await limiter.release_download(user_id, request_key)
        assert await limiter.reserve_download(user_id, request_key) == 1
    finally:
        await redis.delete(*keys)
        await redis.aclose()
        await other.aclose()
