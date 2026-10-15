from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ChatType
from pydantic import SecretStr

from music_bot.bot import handlers
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.config import Settings
from music_bot.models import DirectTrackUrl, Provider, Track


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
    def __init__(self, text: str, message_id: int = 11) -> None:
        self.text = text
        self.message_id = message_id
        self.chat = SimpleNamespace(id=42, type=ChatType.PRIVATE)
        self.from_user = SimpleNamespace(id=42)
        self.entities: list[object] = []
        self.replies: list[str] = []

    async def answer(self, text: str, **kwargs: object) -> None:
        self.replies.append(text)


class Limiter:
    async def allow_message(self, user_id: int) -> bool:
        return True

    async def allow_direct_lookup(self, user_id: int) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://malicious.com/test",
        "https://open.spotify.com.evil.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://127.0.0.1/test",
        "https://youtube.com/watch?v=xxx&list=PL123",
        "https://example.org/track/song",
    ],
)
async def test_untrusted_url_is_dropped_before_network(url: str) -> None:
    app = _handlers()
    app.limiter = Limiter()
    message = FakeMessage(url)
    await app.on_message(message)
    assert message.replies == []


@pytest.mark.asyncio
async def test_trusted_album_is_rejected_at_boundary() -> None:
    app = _handlers()
    app.limiter = Limiter()
    message = FakeMessage("https://open.spotify.com/album/11dFghVXANMlKmJXsNCbNl")
    await app.on_message(message)
    assert message.replies == []


@pytest.mark.asyncio
async def test_oversized_text_is_dropped_before_url_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _handlers()
    app.limiter = Limiter()
    message = FakeMessage("a" * 4096)

    def forbidden(value: str) -> bool:
        raise AssertionError("oversized text reached the url classifier")

    monkeypatch.setattr(handlers, "looks_like_url", forbidden)
    await app.on_message(message)
    assert message.replies == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
        "https://music.apple.com/jp/song/夜に駆ける/1549485434",
        "https://music.apple.com/jp/album/%E5%A4%9C%E3%81%AB/1549485242?i=1549485434",
        "https://open.spotify.com/intl-fr/track/0HNYNlw8qpQl0tIV6eDiJm?si=share",
    ],
)
async def test_valid_url_uses_direct_job_without_result_session(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    app = _handlers()
    app.limiter = Limiter()
    app.sessions = object()
    called: list[dict[str, Any]] = []

    class Resolver:
        async def resolve(self, direct: object) -> Track:
            assert isinstance(direct, DirectTrackUrl)
            return Track(
                provider=direct.provider,
                provider_id=direct.track_id,
                title="Never Gonna Give You Up",
                artist="Rick Astley",
                url=direct.clean_url,
                duration_seconds=212,
                direct=True,
            )

    async def status(*args: object) -> None:
        return None

    async def schedule(*args: object, **kwargs: Any) -> None:
        called.append(kwargs)

    app.direct = Resolver()
    monkeypatch.setattr(handlers, "get_download_status", status)
    monkeypatch.setattr(handlers.BotHandlers, "_schedule_download", schedule)
    message = FakeMessage(url)
    await app.on_message(message)
    assert len(called) == 1
    assert called[0]["dedupe_active_track"] is True
    assert len(called[0]["request_key"]) == 64


@pytest.mark.asyncio
async def test_spotify_short_link_resolves_before_metadata_and_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _handlers()
    app.limiter = Limiter()
    short_calls: list[str] = []
    jobs: list[Track] = []

    class ShortResolver:
        async def resolve(self, url: str) -> object:
            short_calls.append(url)
            return parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")

    class TrackResolver:
        async def resolve(self, direct: object) -> Track:
            assert isinstance(direct, DirectTrackUrl)
            assert direct.track_id == "11dFghVXANMlKmJXsNCbNl"
            return Track(
                provider=Provider.SPOTIFY,
                provider_id="11dFghVXANMlKmJXsNCbNl",
                title="Example Song",
                artist="Example Artist",
                url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
                duration_seconds=180,
                direct=True,
            )

    async def schedule(*args: object, **kwargs: Any) -> None:
        assert isinstance(args[5], Track)
        jobs.append(args[5])

    app.short_links = ShortResolver()
    app.direct = TrackResolver()
    monkeypatch.setattr(handlers.BotHandlers, "_schedule_download", schedule)
    await app.on_message(FakeMessage("https://spotify.link/AbC123?si=tracker"))
    assert short_calls == ["https://spotify.link/AbC123"]
    assert len(jobs) == 1
    assert jobs[0].provider is Provider.SPOTIFY


@pytest.mark.asyncio
async def test_soundcloud_short_link_resolves_before_metadata_and_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _handlers()
    app.limiter = Limiter()
    jobs: list[Track] = []

    class ShortResolver:
        async def resolve(self, url: str) -> DirectTrackUrl:
            assert url == "https://on.soundcloud.com/AbC123"
            return parse_direct_track_url("https://soundcloud.com/artist/example-track")

    class TrackResolver:
        async def resolve(self, direct: DirectTrackUrl) -> Track:
            return Track(
                provider=direct.provider,
                provider_id=direct.track_id,
                title="Example Song",
                artist="Example Artist",
                url=direct.clean_url,
                duration_seconds=180,
                direct=True,
            )

    async def schedule(*args: object, **kwargs: Any) -> None:
        assert isinstance(args[5], Track)
        jobs.append(args[5])

    app.soundcloud_short_links = ShortResolver()
    app.direct = TrackResolver()
    monkeypatch.setattr(handlers.BotHandlers, "_schedule_download", schedule)
    await app.on_message(FakeMessage("https://on.soundcloud.com/AbC123?utm=share"))
    assert len(jobs) == 1
    assert jobs[0].provider is Provider.SOUNDCLOUD
