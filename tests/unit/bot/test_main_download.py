import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from redis.exceptions import RedisError

from music_bot.bot import handlers
from music_bot.config import Settings
from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
    EnqueuedDownload,
)


def _handlers() -> handlers.BotHandlers:
    return handlers.BotHandlers(
        settings=Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")),
        limiter=AsyncMock(),
        results=AsyncMock(),
        cache=AsyncMock(),
        search=AsyncMock(),
        direct=AsyncMock(),
        short_links=AsyncMock(),
        soundcloud_short_links=AsyncMock(),
        sessions=AsyncMock(),
    )


class FakeMessage:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(id=42)
        self.replies: list[str] = []

    async def answer(self, text: str) -> None:
        self.replies.append(text)


async def test_unknown_delivery_reports_uncertainty_without_retry_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)

    async def unknown(*args: object) -> str:
        return "delivery_unknown"

    monkeypatch.setattr(handlers, "get_download_status", unknown)
    message = FakeMessage()
    await app._schedule_download(message, 42, "abcdefghijkl", 0, _track())
    assert message.replies == ["статус отправки неизвестен. проверь чат перед повтором"]


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )


@pytest.mark.asyncio
async def test_stalled_database_does_not_fill_webhook_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)
    entered = asyncio.Event()

    async def stalled_status(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(handlers, "get_download_status", stalled_status)
    monkeypatch.setattr(handlers, "_DOWNLOAD_STATUS_TIMEOUT_SECONDS", 0.2)
    first = FakeMessage()
    second = FakeMessage()
    pending = asyncio.create_task(app._schedule_download(first, 42, "abcdefghijkl", 0, _track()))
    await entered.wait()
    await app._schedule_download(second, 42, "abcdefghijkl", 0, _track())
    await pending

    assert second.replies == ["очередь загрузки занята. попробуй позже"]
    assert first.replies == ["очередь загрузки временно недоступна"]
    await asyncio.wait_for(app._enqueue_slots.acquire(), timeout=0.01)
    app._enqueue_slots.release()


@pytest.mark.asyncio
async def test_download_reports_rate_redis_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)

    async def missing_status(*args: object) -> None:
        return None

    class FailedLimiter:
        async def reserve_download(self, user_id: int, request_key: str) -> int:
            raise RedisError("unavailable")

    app.limiter = FailedLimiter()
    monkeypatch.setattr(handlers, "get_download_status", missing_status)
    message = FakeMessage()

    await app._schedule_download(message, 42, "abcdefghijkl", 0, _track())

    assert message.replies == ["очередь загрузки временно недоступна"]


@pytest.mark.asyncio
async def test_concurrent_duplicate_callback_enqueues_once(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(2)
    calls = 0

    async def missing_status(*args: object) -> None:
        return None

    async def enqueue(*args: object) -> EnqueuedDownload:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return EnqueuedDownload(uuid.uuid4(), "pending", True)

    class Limiter:
        def __init__(self) -> None:
            self.seen: set[str] = set()

        async def reserve_download(self, user_id: int, request_key: str) -> int:
            if request_key in self.seen:
                return 2
            self.seen.add(request_key)
            return 1

    app.limiter = Limiter()
    monkeypatch.setattr(handlers, "get_download_status", missing_status)
    monkeypatch.setattr(handlers, "enqueue_download", enqueue)
    first = FakeMessage()
    second = FakeMessage()
    await asyncio.gather(
        app._schedule_download(first, 42, "abcdefghijkl", 0, _track()),
        app._schedule_download(second, 42, "abcdefghijkl", 0, _track()),
    )

    assert calls == 1
    assert sorted(first.replies + second.replies) == [
        "задание принято. mp3 придет после обработки",
        "запрос уже обрабатывается",
    ]


@pytest.mark.asyncio
async def test_queue_full_releases_download_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)

    async def missing_status(*args: object) -> None:
        return None

    async def full_queue(*args: object) -> None:
        raise DownloadQueueFull

    class Limiter:
        def __init__(self) -> None:
            self.released = False

        async def reserve_download(self, user_id: int, request_key: str) -> int:
            return 1

        async def release_download(self, user_id: int, request_key: str) -> None:
            self.released = True

    limiter = Limiter()
    app.limiter = limiter
    monkeypatch.setattr(handlers, "get_download_status", missing_status)
    monkeypatch.setattr(handlers, "enqueue_download", full_queue)
    message = FakeMessage()
    await app._schedule_download(message, 42, "abcdefghijkl", 0, _track())

    assert limiter.released
    assert message.replies == ["очередь загрузки занята. попробуй позже"]


@pytest.mark.asyncio
async def test_preinsert_database_failure_refunds_download(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _handlers()
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)

    async def missing_status(*args: object) -> None:
        return None

    async def unavailable(*args: object) -> None:
        raise DownloadAdmissionNotStarted

    class Limiter:
        def __init__(self) -> None:
            self.released = False

        async def reserve_download(self, user_id: int, request_key: str) -> int:
            return 1

        async def release_download(self, user_id: int, request_key: str) -> None:
            self.released = True

    limiter = Limiter()
    app.limiter = limiter
    monkeypatch.setattr(handlers, "get_download_status", missing_status)
    monkeypatch.setattr(handlers, "enqueue_download", unavailable)
    message = FakeMessage()
    await app._schedule_download(message, 42, "abcdefghijkl", 0, _track())

    assert limiter.released
    assert message.replies == ["очередь загрузки временно недоступна"]
