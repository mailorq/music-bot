import asyncio
import gzip
from collections.abc import AsyncIterator
from functools import partial
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from music_bot.bot.main import MusicBot
from music_bot.bot.webhook import BODY_LIMIT
from music_bot.config import Settings

_HEADER = "X-Telegram-Bot-Api-Secret-Token"
_SECRET = "fixture" * 5
_BODY = b'{"update_id":1}'


@pytest.fixture
async def webhook(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[MusicBot, TestClient]]:
    bot = MusicBot(
        Settings(
            _env_file=None,
            bot_token="123456:testtoken",
            webhook_base_url="https://example.com",
            webhook_secret=_SECRET,
        )
    )
    captured: list[web.Application] = []
    monkeypatch.setattr(web, "run_app", lambda app, **kwargs: captured.append(app))
    monkeypatch.setattr(bot, "_warm_providers", AsyncMock())
    monkeypatch.setattr(bot.bot, "set_webhook", AsyncMock())
    bot.run_webhook()
    async with TestClient(TestServer(captured[0])) as client:
        yield bot, client


@pytest.mark.parametrize(
    "headers,body,status",
    [
        ({_HEADER: "invalid"}, _BODY, 401),
        ({_HEADER: _SECRET, "Content-Encoding": "gzip"}, gzip.compress(_BODY), 415),
        ({_HEADER: _SECRET}, b" " * (BODY_LIMIT + 1), 413),
        ({_HEADER: _SECRET}, b"{}", 400),
    ],
    ids=["unauthenticated", "compressed", "oversized", "invalid_update"],
)
async def test_webhook_rejects_input_before_dispatch(
    webhook: tuple[MusicBot, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    body: bytes,
    status: int,
) -> None:
    bot, client = webhook
    dispatch = AsyncMock()
    monkeypatch.setattr(bot.dispatcher, "feed_update", dispatch)
    async with client.post("/webhook", headers=headers, data=body) as response:
        assert response.status == status
    dispatch.assert_not_called()


async def test_webhook_waits_for_update_handler(
    webhook: tuple[MusicBot, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, client = webhook
    started = asyncio.Event()
    release = asyncio.Event()

    async def handle(*args: object, **kwargs: object) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(bot.dispatcher, "feed_update", handle)
    monkeypatch.setattr(
        bot.dispatcher,
        "feed_webhook_update",
        partial(bot.dispatcher.feed_webhook_update, _timeout=0),
    )
    request = asyncio.ensure_future(client.post("/webhook", headers={_HEADER: _SECRET}, data=_BODY))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(request), timeout=0.1)
    finally:
        release.set()
        response = await asyncio.wait_for(request, timeout=2)
        async with response:
            assert response.status == 200 and await response.json() == {}


async def test_authenticated_body_read_has_a_deadline(
    webhook: tuple[MusicBot, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, client = webhook
    dispatch = AsyncMock()
    monkeypatch.setattr(bot.dispatcher, "feed_update", dispatch)
    monkeypatch.setattr("music_bot.bot.webhook._BODY_TIMEOUT_SECONDS", 0.05)
    release = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        yield _BODY[:1]
        await release.wait()
        yield _BODY[1:]

    try:
        async with client.post("/webhook", headers={_HEADER: _SECRET}, data=body()) as response:
            assert response.status == 408
    finally:
        release.set()
    dispatch.assert_not_called()
