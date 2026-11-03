import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from math import ceil
from typing import cast

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text as sql_text
from sqlalchemy.exc import SQLAlchemyError

from music_bot.bot.handlers import BotHandlers
from music_bot.catalog.direct import DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.providers import (
    BandcampAdapter,
    SearchBackend,
    YoutubeSearchProvider,
    iTunesSearchAdapter,
)
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.search import SearchService
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.config import Settings
from music_bot.jobs.admission import DownloadAdmission
from music_bot.models import Provider
from music_bot.runtime.logging import configure_logging, shutdown_logging
from music_bot.runtime.metrics import start_metrics
from music_bot.runtime.processes import METADATA_PROCESS_PARALLELISM
from music_bot.storage.postgres import create_async_sessions
from music_bot.storage.redis import RateLimiter, ResultStore, SearchCache

logger = logging.getLogger(__name__)


class MusicBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.bot = Bot(
            token=settings.bot_token.get_secret_value(),
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dispatcher = Dispatcher(disable_fsm=True)
        self.redis = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
            max_connections=128,
            health_check_interval=30,
        )
        self.cache_redis = (
            Redis.from_url(
                settings.cache_redis_url,
                socket_connect_timeout=1,
                socket_timeout=1,
                max_connections=128,
                health_check_interval=30,
            )
            if settings.cache_redis_url is not None
            else self.redis
        )
        self.results = ResultStore(self.cache_redis)
        self.cache = SearchCache(
            self.cache_redis,
            lock_redis=self.redis,
            fill_ttl_seconds=max(15, ceil(settings.search_timeout_seconds) + 10),
        )
        self.limiter = RateLimiter(self.redis)
        self.sessions, self.engine = create_async_sessions(settings.database_url)
        self.admission = DownloadAdmission(self.sessions, self.limiter)
        self._handlers_registered = False
        self.provider_gate = ProviderGate(
            host_parallelism={"youtube": 1, "spotify": 1, "soundcloud": 1}
        )
        self._extractor_slots = asyncio.Semaphore(METADATA_PROCESS_PARALLELISM)

        providers: list[SearchBackend] = [
            SDKProvider(Provider.YOUTUBE_MUSIC, search_timeout=settings.search_timeout_seconds),
            iTunesSearchAdapter(),
            BandcampAdapter(self._extractor_slots),
        ]
        direct_soundcloud: SDKProvider | None = None
        direct_spotify: SDKProvider | None = None
        if settings.soundcloud_client_id is not None:
            direct_soundcloud = SDKProvider(
                Provider.SOUNDCLOUD,
                settings.soundcloud_client_id,
                search_timeout=settings.search_timeout_seconds,
            )
            providers.append(direct_soundcloud)
        if settings.spotify_client_id is not None and settings.spotify_client_secret is not None:
            direct_spotify = SDKProvider(
                Provider.SPOTIFY,
                settings.spotify_client_id,
                settings.spotify_client_secret,
                search_timeout=settings.search_timeout_seconds,
            )
            providers.append(direct_spotify)
        self.direct = DirectResolver(
            direct_spotify,
            direct_soundcloud,
            gate=self.provider_gate,
            admit=self._admit_provider,
            extractor_slots=self._extractor_slots,
        )
        self.short_links = SpotifyShortResolver(gate=self.provider_gate)
        self.soundcloud_short_links = SoundcloudShortResolver(gate=self.provider_gate)
        self.search = SearchService(
            providers,
            timeout_seconds=settings.search_timeout_seconds,
            youtube_fallback=YoutubeSearchProvider(self._extractor_slots),
            admit=self._admit_provider,
            gate=self.provider_gate,
        )

    def _register_handlers(self) -> None:
        if self._handlers_registered:
            return
        handlers = BotHandlers(
            settings=self.settings,
            limiter=self.limiter,
            results=self.results,
            cache=self.cache,
            search=self.search,
            direct=self.direct,
            short_links=self.short_links,
            soundcloud_short_links=self.soundcloud_short_links,
            admission=self.admission,
        )
        self.dispatcher.message.register(handlers.start, CommandStart())
        self.dispatcher.message.register(handlers.on_message)
        self.dispatcher.callback_query.register(handlers.on_callback)
        self._handlers_registered = True

    async def _admit_provider(self, provider: Provider) -> bool:
        if provider is Provider.ITUNES:
            return await self.limiter.allow_itunes_search()
        return True

    async def run_polling(self) -> None:
        try:
            self._register_handlers()
            await self._warm_providers()
            await self.dispatcher.start_polling(
                self.bot,
                allowed_updates=["message", "callback_query"],
                tasks_concurrency_limit=64,
            )
        finally:
            await self._close_resources()

    async def _warm_providers(self) -> None:
        providers = [
            provider for provider in self.search._providers if isinstance(provider, SDKProvider)
        ]
        results = await asyncio.gather(
            *(provider.warmup() for provider in providers), return_exceptions=True
        )
        for provider, result in zip(providers, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "provider startup failed",
                    extra={"provider": provider.name.value, "error_type": type(result).__name__},
                )

    async def _close_resources(self) -> None:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self.engine.dispose)
            if self.cache_redis is not self.redis:
                stack.push_async_callback(self.cache_redis.aclose)
            stack.push_async_callback(self.redis.aclose)
            stack.push_async_callback(self.search.aclose)
            stack.push_async_callback(self.direct.aclose)

    def run_webhook(self) -> None:
        if self.settings.webhook_base_url is None or self.settings.webhook_secret is None:
            raise ValueError("webhook url and secret are required")
        self._register_handlers()
        base_url = self.settings.webhook_base_url
        slots = asyncio.Semaphore(128)

        @web.middleware
        async def admit(
            request: web.Request,
            handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
        ) -> web.StreamResponse:
            try:
                await asyncio.wait_for(slots.acquire(), timeout=0.05)
            except TimeoutError:
                raise web.HTTPServiceUnavailable() from None
            try:
                return await handler(request)
            finally:
                slots.release()

        app = web.Application(client_max_size=64 * 1024, middlewares=[admit])

        async def readiness(_: web.Request) -> web.Response:
            try:
                await cast(Awaitable[bool], self.redis.ping())
                await cast(Awaitable[bool], self.cache_redis.ping())
                async with self.engine.connect() as connection:
                    await connection.execute(sql_text("select 1"))
            except RedisError, SQLAlchemyError, TimeoutError:
                raise web.HTTPServiceUnavailable() from None
            return web.Response(text="ok")

        app.router.add_get("/health", readiness)
        secret = self.settings.webhook_secret.get_secret_value()
        handler = SimpleRequestHandler(
            dispatcher=self.dispatcher,
            bot=self.bot,
            secret_token=secret,
            handle_in_background=False,
        )
        handler.register(app, path="/webhook")
        setup_application(app, self.dispatcher, bot=self.bot)

        async def lifespan(_: web.Application) -> AsyncIterator[None]:
            try:
                await self._warm_providers()
                await self.bot.set_webhook(
                    f"{base_url.rstrip('/')}/webhook",
                    allowed_updates=["message", "callback_query"],
                    secret_token=secret,
                )
                yield
            finally:
                async with AsyncExitStack() as stack:
                    stack.push_async_callback(self.bot.session.close)
                    stack.push_async_callback(self._close_resources)

        app.cleanup_ctx.append(lifespan)
        web.run_app(app, host=self.settings.webhook_host, port=self.settings.webhook_port)


def run() -> None:
    settings = Settings()
    configure_logging(settings.bot_token.get_secret_value())
    try:
        start_metrics(settings.metrics_port)
        app = MusicBot(settings)
        if settings.webhook_base_url is not None:
            app.run_webhook()
        else:
            asyncio.run(app.run_polling())
    finally:
        shutdown_logging()


if __name__ == "__main__":
    run()
