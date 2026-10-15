from typing import cast

import pytest
from redis.asyncio import Redis

from music_bot.bot.views import search_results_view, track_detail_view
from music_bot.models import Provider, Track
from music_bot.storage.redis import ResultStore, SearchCache


class MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.ttl: int | None = None

    async def set(self, key: str, value: bytes, ex: int, nx: bool = False) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.ttl = ex
        return True

    async def get(self, key: str) -> bytes | None:
        return self.values.get(key)


class MemoryLockRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttl: int | None = None

    async def set(self, key: str, value: str, ex: int, nx: bool) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.ttl = ex
        return True

    async def exists(self, key: str) -> bool:
        return key in self.values

    async def eval(self, script: str, count: int, key: str, token: str) -> int:
        if count == 1 and self.values.get(key) == token:
            del self.values[key]
            return 1
        return 0


@pytest.mark.asyncio
async def test_cache_eviction_does_not_release_fill_lock() -> None:
    data = MemoryRedis()
    locks = MemoryLockRedis()
    cache = SearchCache(cast(Redis, data), lock_redis=cast(Redis, locks), fill_ttl_seconds=40)
    token = await cache.acquire_fill("Wonderwall", 5)
    assert token is not None
    assert locks.ttl == 40
    data.values.clear()
    assert await cache.acquire_fill("Wonderwall", 5) is None
    await cache.release_fill("Wonderwall", 5, token)
    assert await cache.acquire_fill("Wonderwall", 5) is not None


@pytest.mark.asyncio
async def test_result_session_is_bound_to_user_and_index() -> None:
    redis = MemoryRedis()
    store = ResultStore(cast(Redis, redis), ttl_seconds=60)
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="title",
        artist="artist",
        url="https://music.youtube.com/watch?v=ZrOKjDZOtkA",
    )

    token, _ = await store.save_message(42, 42, 100, [track], "secret")

    assert len(token) == 12
    assert redis.ttl == 60
    assert await store.get(token, 0, 42) == track
    assert await store.get(token, 0, 43) is None
    assert await store.get(token, 1, 42) is None
    assert await store.get("missing-token", 0, 42) is None


@pytest.mark.asyncio
async def test_result_message_replay_preserves_original_buttons() -> None:
    redis = MemoryRedis()
    store = ResultStore(cast(Redis, redis), ttl_seconds=300)
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://open.spotify.com/track/sample",
    )
    token, first = await store.save_message(42, 42, 100, [track], "secret")
    replay_token, replay = await store.save_message(
        42, 42, 100, [track.model_copy(update={"title": "Other"})], "secret"
    )
    assert len(token) == 12
    assert token == replay_token
    assert first == replay == [track]
    assert redis.ttl == 300


@pytest.mark.asyncio
async def test_search_cache_shares_normalized_query_without_storing_raw_text() -> None:
    redis = MemoryRedis()
    cache = SearchCache(cast(Redis, redis), ttl_seconds=60)
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://open.spotify.com/track/sample",
    )

    await cache.set("Oasis Wonderwall", 5, [track])

    assert await cache.get("oasis wonderwall", 5) == [track]
    assert await cache.get("oasis wonderwall", 10) is None
    assert redis.ttl == 60
    assert "Oasis" not in next(iter(redis.values))


def test_search_result_view_escapes_provider_text() -> None:
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        duration_seconds=259,
        title="<song>",
        artist="a & b",
        url="https://open.spotify.com/track/sample",
    )

    text, markup = search_results_view([track], "abcdefghijkl")

    assert "&lt;song&gt;" in text
    assert "a &amp; b" in text
    assert "<song>" not in text
    assert markup.inline_keyboard[0][0].url == track.url
    assert markup.inline_keyboard[0][1].callback_data == "download:abcdefghijkl:0"


def test_track_detail_exposes_link_and_download_action() -> None:
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://open.spotify.com/track/sample",
    )

    text, markup = track_detail_view(track, "abcdefghijkl", 2)

    assert "YouTube" in text
    assert markup.inline_keyboard[0][0].url == track.url
    assert markup.inline_keyboard[1][0].callback_data == "download:abcdefghijkl:2"
