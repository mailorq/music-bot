import asyncio
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from music_bot.bot.handlers import BotHandlers
from music_bot.config import Settings
from music_bot.jobs import admission
from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track
from music_bot.storage.postgres import EnqueuedDownload


class FakeMessage:
    def __init__(self) -> None:
        self.chat = SimpleNamespace(id=43)
        self.replies: list[str] = []

    async def answer(self, text: str) -> None:
        self.replies.append(text)


@pytest.fixture
def handlers() -> BotHandlers:
    return BotHandlers(
        settings=Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")),
        limiter=AsyncMock(),
        results=AsyncMock(),
        cache=AsyncMock(),
        search=AsyncMock(),
        direct=AsyncMock(),
        short_links=AsyncMock(),
        soundcloud_short_links=AsyncMock(),
        admission=AsyncMock(spec=DownloadAdmission),
    )


@pytest.fixture
def track() -> Track:
    return Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=180,
        title="Example Song",
        artist="Example Artist",
        url="https://music.youtube.com/watch?v=sample",
    )


@pytest.mark.parametrize(
    "result,text",
    [
        (AdmissionResult("existing", "sent"), "mp3 уже отправлен"),
        (AdmissionResult("existing", "pending"), "задание уже принято"),
        (AdmissionResult("existing", "processing"), "задание уже обрабатывается"),
        (AdmissionResult("existing", "failed"), "загрузка не удалась. повтори поиск"),
        (AdmissionResult("duplicate", "processing"), "задание уже принято"),
        (AdmissionResult("duplicate", "sent"), "задание уже принято"),
        (AdmissionResult("duplicate", "failed"), "загрузка не удалась. повтори поиск"),
        (
            AdmissionResult("existing", "delivery_unknown"),
            "статус отправки неизвестен. проверь чат перед повтором",
        ),
        (
            AdmissionResult("duplicate", "delivery_unknown"),
            "статус отправки неизвестен. проверь чат перед повтором",
        ),
        (AdmissionResult("in_flight"), "запрос уже обрабатывается"),
        (AdmissionResult("rate_limited"), "лимит загрузок исчерпан. попробуй позже"),
        (AdmissionResult("created", "pending"), "задание принято. mp3 придет после обработки"),
        (AdmissionResult("busy"), "очередь загрузки занята. попробуй позже"),
        (AdmissionResult("full"), "очередь загрузки занята. попробуй позже"),
        (AdmissionResult("unavailable"), "очередь загрузки временно недоступна"),
    ],
)
async def test_admission_result_is_rendered_without_changing_request_identity(
    handlers: BotHandlers, track: Track, result: AdmissionResult, text: str
) -> None:
    handlers.admission.admit.return_value = result
    message = FakeMessage()

    await handlers._schedule_download(message, 42, "abcdefghijkl", 0, track)

    assert message.replies == [text]
    handlers.admission.admit.assert_awaited_once_with(
        user_id=42,
        chat_id=43,
        track=track,
        request_key=hashlib.sha256(b"42:abcdefghijkl:0").hexdigest(),
        dedupe_active_track=False,
    )


@pytest.mark.parametrize("kind", ["existing", "duplicate"])
async def test_direct_failure_prompts_new_link(
    handlers: BotHandlers, track: Track, kind: str
) -> None:
    handlers.admission.admit.return_value = AdmissionResult(kind, "failed")
    message = FakeMessage()

    await handlers._schedule_download(message, 42, "", 0, track.model_copy(update={"direct": True}))

    assert message.replies == ["загрузка не удалась. пришли ссылку еще раз"]


def _real_admission(handlers: BotHandlers, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    enqueue = AsyncMock(return_value=EnqueuedDownload(uuid.uuid4(), "pending", True))
    limiter = AsyncMock()
    limiter.reserve_download.return_value = 1
    monkeypatch.setattr(admission, "get_download_status", AsyncMock(return_value=None))
    monkeypatch.setattr(admission, "enqueue_download", enqueue)
    handlers.admission = DownloadAdmission(Mock(), limiter, max_concurrent=1)
    return SimpleNamespace(enqueue=enqueue, limiter=limiter)


async def test_slow_telegram_reply_does_not_hold_admission_capacity(
    handlers: BotHandlers, track: Track, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = _real_admission(handlers, monkeypatch)
    entered = asyncio.Event()
    finish = asyncio.Event()

    class SlowMessage(FakeMessage):
        async def answer(self, text: str) -> None:
            entered.set()
            await finish.wait()
            await super().answer(text)

    first = SlowMessage()
    pending = asyncio.create_task(handlers._schedule_download(first, 42, "abcdefghijkl", 0, track))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        second = FakeMessage()
        await handlers._schedule_download(second, 42, "abcdefghijkl", 1, track)
        assert second.replies == ["задание принято. mp3 придет после обработки"]
        assert flow.enqueue.await_count == 2
        flow.limiter.release_download.assert_not_awaited()
    finally:
        finish.set()
        await pending


@pytest.mark.parametrize("error", [OSError("telegram failed"), TimeoutError("telegram timed out")])
async def test_failed_telegram_reply_never_repeats_admission_or_refunds_committed_job(
    handlers: BotHandlers, track: Track, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    flow = _real_admission(handlers, monkeypatch)
    message = FakeMessage()
    message.answer = AsyncMock(side_effect=error)

    with pytest.raises(type(error)):
        await handlers._schedule_download(message, 42, "abcdefghijkl", 0, track)

    message.answer.assert_awaited_once()
    flow.enqueue.assert_awaited_once()
    flow.limiter.release_download.assert_not_awaited()
