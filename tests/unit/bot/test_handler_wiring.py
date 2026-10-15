from datetime import UTC, datetime
from unittest.mock import AsyncMock

from aiogram.types import Chat, Message, Update, User
from pydantic import SecretStr

from music_bot.bot.main import MusicBot
from music_bot.catalog.direct import DirectResolver
from music_bot.catalog.search import SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.config import Settings
from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track


async def test_dispatcher_uses_replacements_registered_once() -> None:
    app = MusicBot(Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")))
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="dQw4w9WgXcQ",
        title="Example Song",
        artist="Example Artist",
        url="https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        duration_seconds=180,
    )
    await app.search.aclose()
    await app.direct.aclose()
    await app.bot.session.close()
    app.search = AsyncMock(spec=SearchService)
    app.search.search.return_value = [track]
    app.direct = AsyncMock(spec=DirectResolver)
    app.direct.resolve.return_value = track
    app.limiter = AsyncMock()
    app.cache = AsyncMock()
    app.cache.get.return_value = None
    app.cache.acquire_fill.return_value = "owner"
    app.results = AsyncMock()
    app.results.save_message.return_value = ("abcdefghijkl", [track])
    app.short_links = AsyncMock()
    app.soundcloud_short_links = AsyncMock()
    direct_url = parse_direct_track_url(track.url)
    app.short_links.resolve.return_value = direct_url
    app.soundcloud_short_links.resolve.return_value = direct_url
    app.bot.session = AsyncMock(return_value=True)
    app.admission = AsyncMock(spec=DownloadAdmission)
    app.admission.admit.return_value = AdmissionResult("created", "pending")
    try:
        app._register_handlers()
        app._register_handlers()
        assert len(app.dispatcher.message.handlers) == 2
        assert len(app.dispatcher.callback_query.handlers) == 1

        for index, text in enumerate(
            [
                "Example Song",
                track.url,
                "https://spotify.link/AbC123",
                "https://on.soundcloud.com/AbC123",
            ],
            start=1,
        ):
            update = Update(
                update_id=index,
                message=Message(
                    message_id=index,
                    date=datetime.now(UTC),
                    chat=Chat(id=42, type="private"),
                    from_user=User(id=42, is_bot=False, first_name="test"),
                    text=text,
                ),
            )
            await app.dispatcher.feed_update(app.bot, update)

        app.search.search.assert_awaited_once()
        app.results.save_message.assert_awaited_once()
        app.short_links.resolve.assert_awaited_once_with("https://spotify.link/AbC123")
        app.soundcloud_short_links.resolve.assert_awaited_once_with(
            "https://on.soundcloud.com/AbC123"
        )
        assert app.direct.resolve.await_count == 3
        assert app.admission.admit.await_count == 3
    finally:
        await app._close_resources()
        await app.bot.session.close()
