import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from music_bot.bot.handlers import BotHandlers
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.config import Settings
from music_bot.storage.redis import RateLimiter, SearchCache


@pytest.fixture
def app() -> BotHandlers:
    bot = BotHandlers(
        settings=Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")),
        cache=AsyncMock(spec=SearchCache),
        search=AsyncMock(spec=SearchService),
        limiter=AsyncMock(spec=RateLimiter),
        results=AsyncMock(),
        direct=AsyncMock(),
        short_links=AsyncMock(),
        soundcloud_short_links=AsyncMock(),
        admission=AsyncMock(),
    )
    bot.cache.get.return_value = None
    bot.cache.acquire_fill.return_value = "owner"
    bot.limiter.allow_upstream_search.return_value = True
    return bot


async def test_empty_cache_hit_skips_lock_quota_and_provider(app: BotHandlers) -> None:
    app.cache.get.return_value = []

    assert await app._search_cached("example") == []

    app.cache.acquire_fill.assert_not_awaited()
    app.limiter.allow_upstream_search.assert_not_awaited()
    app.search.search.assert_not_awaited()


async def test_fill_waiter_does_not_spend_quota_or_release_owner_lock(app: BotHandlers) -> None:
    app.cache.acquire_fill.return_value = None
    app.cache.wait_for_fill.return_value = []

    assert await app._search_cached("example") == []

    app.cache.wait_for_fill.assert_awaited_once()
    app.cache.release_fill.assert_not_awaited()
    app.limiter.allow_upstream_search.assert_not_awaited()
    app.search.search.assert_not_awaited()


async def test_fill_owner_rechecks_cache_before_upstream_admission(app: BotHandlers) -> None:
    app.cache.get.side_effect = [None, []]

    assert await app._search_cached("example") == []

    app.limiter.allow_upstream_search.assert_not_awaited()
    app.search.search.assert_not_awaited()
    app.cache.release_fill.assert_awaited_once_with(
        "example", app.settings.max_search_results, "owner"
    )


async def test_quota_denial_releases_lock_without_caching_empty_success(app: BotHandlers) -> None:
    app.limiter.allow_upstream_search.return_value = False

    assert await app._search_cached("example") is None

    app.search.search.assert_not_awaited()
    app.cache.set.assert_not_awaited()
    app.cache.release_fill.assert_awaited_once()


async def test_busy_provider_is_not_cached_as_empty_success(app: BotHandlers) -> None:
    app.search.search.side_effect = SearchBusyError

    assert await app._search_cached("example") is None

    app.cache.set.assert_not_awaited()
    app.cache.release_fill.assert_awaited_once()


async def test_successful_empty_search_is_cached(app: BotHandlers) -> None:
    app.search.search.return_value = []

    assert await app._search_cached("example") == []

    app.cache.set.assert_awaited_once_with("example", app.settings.max_search_results, [])
    app.cache.release_fill.assert_awaited_once()


@pytest.mark.parametrize("error", [RuntimeError("provider failed"), asyncio.CancelledError()])
async def test_provider_failure_or_cancellation_releases_owner_lock(
    app: BotHandlers, error: BaseException
) -> None:
    app.search.search.side_effect = error

    with pytest.raises(type(error)):
        await app._search_cached("example")

    app.cache.set.assert_not_awaited()
    app.cache.release_fill.assert_awaited_once_with(
        "example", app.settings.max_search_results, "owner"
    )
