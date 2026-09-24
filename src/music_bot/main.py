import asyncio
import logging
import re

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from music_bot.config import Settings
from music_bot.models import SearchQuery
from music_bot.providers import (
    SearchProvider,
    SoundcloudProvider,
    SpotifyProvider,
    YoutubeMusicProvider,
)
from music_bot.search import SearchService
from music_bot.state import RateLimiter, ResultStore
from music_bot.views import search_results_view, track_detail_view

logger = logging.getLogger(__name__)
_VIEW_CALLBACK = re.compile(r"^view:([A-Za-z0-9_-]{12}):([0-9])$")


class MusicBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.bot = Bot(
            token=settings.bot_token.get_secret_value(),
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dispatcher = Dispatcher()
        self.redis = Redis.from_url(settings.redis_url)
        self.results = ResultStore(self.redis)
        self.limiter = RateLimiter(self.redis)

        providers: list[SearchProvider] = [YoutubeMusicProvider()]
        if settings.soundcloud_client_id is not None:
            providers.append(SoundcloudProvider(settings.soundcloud_client_id.get_secret_value()))
        if settings.spotify_client_id is not None and settings.spotify_client_secret is not None:
            providers.append(
                SpotifyProvider(
                    settings.spotify_client_id.get_secret_value(),
                    settings.spotify_client_secret.get_secret_value(),
                )
            )
        self.search = SearchService(providers, timeout_seconds=settings.search_timeout_seconds)

        self.dispatcher.message.register(self.start, CommandStart())
        self.dispatcher.message.register(self.on_message)
        self.dispatcher.callback_query.register(self.on_callback)

    async def start(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE:
            return
        await message.answer("пришли название песни. я найду похожие треки на доступных площадках")

    async def on_message(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE:
            return
        if message.from_user is None or message.text is None:
            await message.answer("принимаю только текстовое название песни")
            return
        try:
            query = SearchQuery(text=message.text).text
        except ValidationError:
            await message.answer("нужно название от 2 до 100 символов без ссылок и эмодзи")
            return
        try:
            if not await self.limiter.allow_search(message.from_user.id):
                await message.answer("слишком много запросов. попробуй немного позже")
                return
            tracks = await self.search.search(query, self.settings.max_search_results)
            if not tracks:
                await message.answer("ничего не найдено или источники временно недоступны")
                return
            token = await self.results.save(message.from_user.id, tracks)
        except RedisError:
            logger.exception("redis unavailable during search")
            await message.answer("поиск временно недоступен")
            return
        text, markup = search_results_view(tracks, token)
        await message.answer(text, reply_markup=markup)

    async def on_callback(self, callback: CallbackQuery) -> None:
        if callback.data is None or callback.message is None:
            await callback.answer("результат недоступен")
            return
        match = _VIEW_CALLBACK.fullmatch(callback.data)
        if match is None:
            await callback.answer("неизвестное действие")
            return
        try:
            if not await self.limiter.allow_callback(callback.from_user.id):
                await callback.answer("слишком часто", show_alert=True)
                return
            track = await self.results.get(
                match.group(1), int(match.group(2)), callback.from_user.id
            )
        except RedisError:
            await callback.answer("результат временно недоступен", show_alert=True)
            return
        if track is None:
            await callback.answer("результат устарел. повтори поиск", show_alert=True)
            return
        await callback.answer()
        if not isinstance(callback.message, Message):
            return
        caption, markup = track_detail_view(track)
        if track.artwork_url is not None:
            try:
                await callback.message.answer_photo(
                    photo=track.artwork_url,
                    caption=caption,
                    reply_markup=markup,
                )
                return
            except Exception as error:
                logger.warning("artwork send failed", extra={"error_type": type(error).__name__})
        await callback.message.answer(caption, reply_markup=markup)

    async def run_polling(self) -> None:
        try:
            await self.dispatcher.start_polling(
                self.bot,
                allowed_updates=["message", "callback_query"],
                tasks_concurrency_limit=64,
            )
        finally:
            await self.redis.aclose()

    def run_webhook(self) -> None:
        if self.settings.webhook_base_url is None or self.settings.webhook_secret is None:
            raise ValueError("webhook url and secret are required")
        base_url = self.settings.webhook_base_url
        app = web.Application(client_max_size=64 * 1024)
        secret = self.settings.webhook_secret.get_secret_value()
        handler = SimpleRequestHandler(
            dispatcher=self.dispatcher,
            bot=self.bot,
            secret_token=secret,
            handle_in_background=False,
        )
        handler.register(app, path="/webhook")
        setup_application(app, self.dispatcher, bot=self.bot)

        async def configure_webhook(_: web.Application) -> None:
            await self.bot.set_webhook(
                f"{base_url.rstrip('/')}/webhook",
                allowed_updates=["message", "callback_query"],
                secret_token=secret,
            )

        async def close_redis(_: web.Application) -> None:
            await self.redis.aclose()

        app.on_startup.append(configure_webhook)
        app.on_cleanup.append(close_redis)
        web.run_app(app, host=self.settings.webhook_host, port=self.settings.webhook_port)


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = Settings()
    app = MusicBot(settings)
    if settings.webhook_base_url is not None:
        app.run_webhook()
    else:
        asyncio.run(app.run_polling())


if __name__ == "__main__":
    run()
