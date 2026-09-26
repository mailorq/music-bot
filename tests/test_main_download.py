import asyncio
from types import SimpleNamespace

import pytest
from redis.exceptions import RedisError

from music_bot import main
from music_bot.models import Provider, Track


class FakeMessage:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(id=42)
        self.replies: list[str] = []

    async def answer(self, text: str) -> None:
        self.replies.append(text)


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )


@pytest.mark.asyncio
async def test_stalled_database_does_not_fill_webhook_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = main.MusicBot.__new__(main.MusicBot)
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)
    entered = asyncio.Event()

    async def stalled_status(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "get_download_status", stalled_status)
    monkeypatch.setattr(main, "_DOWNLOAD_STATUS_TIMEOUT_SECONDS", 0.2)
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
    app = main.MusicBot.__new__(main.MusicBot)
    app.sessions = object()
    app._enqueue_slots = asyncio.Semaphore(1)

    async def missing_status(*args: object) -> None:
        return None

    class FailedLimiter:
        async def allow_download(self, user_id: int) -> bool:
            raise RedisError("unavailable")

    app.limiter = FailedLimiter()
    monkeypatch.setattr(main, "get_download_status", missing_status)
    message = FakeMessage()

    await app._schedule_download(message, 42, "abcdefghijkl", 0, _track())

    assert message.replies == ["очередь загрузки временно недоступна"]
