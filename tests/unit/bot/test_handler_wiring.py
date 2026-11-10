from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from pydantic import SecretStr

from music_bot.bot.main import MusicBot
from music_bot.catalog.direct import DirectResolver
from music_bot.catalog.search import SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.config import Settings
from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track


async def test_bandcamp_is_only_available_for_direct_links() -> None:
    app = MusicBot(Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")))
    try:
        providers = {provider.name for provider in app.search._providers}
        assert {Provider.YOUTUBE_MUSIC, Provider.ITUNES} <= providers
        assert Provider.BANDCAMP not in providers
        assert (
            parse_direct_track_url("https://artist.bandcamp.com/track/example").provider
            is Provider.BANDCAMP
        )
    finally:
        await app._close_resources()
        await app.bot.session.close()


@pytest.mark.parametrize("kind", ["message", "callback_query"])
async def test_dispatcher_does_not_retain_state_for_distinct_users(kind: str) -> None:
    app = MusicBot(Settings(_env_file=None, bot_token=SecretStr("123456:testtoken")))
    seen: list[int] = []

    async def receive(event: Message | CallbackQuery) -> None:
        assert event.from_user is not None
        seen.append(event.from_user.id)

    app.dispatcher.observers[kind].register(receive)
    try:
        for user_id in range(1, 257):
            user = User(id=user_id, is_bot=False, first_name="test")
            message = Message(
                message_id=user_id,
                date=datetime.now(UTC),
                chat=Chat(id=user_id, type="private"),
                from_user=user,
                text="Example Song",
            )
            update = (
                Update(update_id=user_id, message=message)
                if kind == "message"
                else Update(
                    update_id=user_id,
                    callback_query=CallbackQuery(
                        id=str(user_id),
                        from_user=user,
                        chat_instance="test",
                        message=message,
                        data="view:abcdefghijkl:0",
                    ),
                )
            )
            await app.dispatcher.feed_update(app.bot, update)

        assert seen == list(range(1, 257))
        storage = app.dispatcher.storage
        assert isinstance(storage, MemoryStorage)
        assert not storage.storage
    finally:
        await app._close_resources()
        await app.bot.session.close()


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
