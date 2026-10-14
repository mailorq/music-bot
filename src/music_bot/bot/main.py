import asyncio
import hashlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from math import ceil
from time import monotonic
from typing import cast

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, MessageEntityType, ParseMode
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text as sql_text
from sqlalchemy.exc import SQLAlchemyError

from music_bot.bot.views import search_results_view, track_detail_view
from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid, DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.providers import (
    BandcampAdapter,
    SearchBackend,
    YoutubeSearchProvider,
    iTunesSearchAdapter,
)
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    looks_like_url,
    parse_direct_track_url,
    parse_soundcloud_short_url,
    parse_spotify_short_url,
)
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.config import Settings
from music_bot.models import Provider, SearchQuery, Track
from music_bot.runtime.logging import configure_logging, shutdown_logging
from music_bot.runtime.metrics import (
    CALLBACK_REQUESTS,
    DIRECT_REQUESTS,
    DOWNLOAD_ENQUEUE,
    SEARCH_CACHE,
    SEARCH_LATENCY,
    SEARCH_REQUESTS,
    start_metrics,
)
from music_bot.runtime.processes import METADATA_PROCESS_PARALLELISM
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
    create_async_sessions,
    enqueue_download,
    get_download_status,
)
from music_bot.storage.redis import RateLimiter, ResultStore, SearchCache

logger = logging.getLogger(__name__)
_RESULT_CALLBACK = re.compile(r"^(view|download):([A-Za-z0-9_-]{12}):([0-9])$")
_DOWNLOAD_STATUS_TIMEOUT_SECONDS = 2.0
_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS = 3.0


class MusicBot:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.bot = Bot(
            token=settings.bot_token.get_secret_value(),
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dispatcher = Dispatcher()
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
        self._enqueue_slots = asyncio.Semaphore(8)
        self.provider_gate = ProviderGate()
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

        self.dispatcher.message.register(self.start, CommandStart())
        self.dispatcher.message.register(self.on_message)
        self.dispatcher.callback_query.register(self.on_callback)

    async def _admit_provider(self, provider: Provider) -> bool:
        if provider is Provider.ITUNES:
            return await self.limiter.allow_itunes_search()
        return True

    async def start(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE or message.from_user is None:
            return
        try:
            if not await self.limiter.allow_message(message.from_user.id):
                return
        except RedisError:
            logger.error("redis unavailable during start")
            return
        await message.answer("пришли название песни или ссылку на один трек")

    async def on_message(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE or message.from_user is None:
            return
        try:
            if not await self.limiter.allow_message(message.from_user.id):
                return
        except RedisError:
            SEARCH_REQUESTS.labels("redis_error").inc()
            logger.error("redis unavailable during message admission")
            return
        if message.text is None:
            SEARCH_REQUESTS.labels("invalid_type").inc()
            await message.answer("принимаю только текстовое название песни")
            return
        if len(message.text) > 2048:
            DIRECT_REQUESTS.labels("oversized").inc()
            return
        if looks_like_url(message.text) or any(
            entity.type in {MessageEntityType.URL, MessageEntityType.TEXT_LINK}
            for entity in message.entities or []
        ):
            await self._handle_direct_url(message)
            return
        try:
            query = SearchQuery(text=message.text).text
        except ValidationError:
            SEARCH_REQUESTS.labels("invalid_query").inc()
            await message.answer("нужно название от 2 до 100 символов без ссылок и эмодзи")
            return
        try:
            if not await self.limiter.allow_search(message.from_user.id):
                SEARCH_REQUESTS.labels("rate_limited").inc()
                return
            tracks = await self._search_cached(query)
            if tracks is None:
                SEARCH_REQUESTS.labels("busy").inc()
                await message.answer("поиск загружен. попробуй немного позже")
                return
            if not tracks:
                SEARCH_REQUESTS.labels("empty").inc()
                await message.answer("ничего не найдено или источники временно недоступны")
                return
            try:
                token, tracks = await self.results.save_message(
                    message.from_user.id,
                    message.chat.id,
                    message.message_id,
                    tracks,
                    self.settings.bot_token.get_secret_value(),
                )
            except ValidationError, RuntimeError:
                SEARCH_REQUESTS.labels("session_error").inc()
                logger.error("result session is unavailable")
                await message.answer("поиск временно недоступен")
                return
            SEARCH_REQUESTS.labels("ok").inc()
        except RedisError:
            SEARCH_REQUESTS.labels("redis_error").inc()
            logger.error("redis unavailable during search")
            await message.answer("поиск временно недоступен")
            return
        text, markup = search_results_view(tracks, token)
        await message.answer(text, reply_markup=markup)

    async def _handle_direct_url(self, message: Message) -> None:
        if message.from_user is None or message.text is None:
            return
        try:
            short_url = parse_spotify_short_url(message.text)
            soundcloud_short_url = (
                None if short_url is not None else parse_soundcloud_short_url(message.text)
            )
            direct = (
                None
                if short_url is not None or soundcloud_short_url is not None
                else parse_direct_track_url(message.text)
            )
        except UnsupportedTrackResource:
            DIRECT_REQUESTS.labels("unsupported_resource").inc()
            return
        except InvalidTrackUrl:
            DIRECT_REQUESTS.labels("rejected").inc()
            return

        user_id = message.from_user.id
        request_key = hashlib.sha256(
            f"direct:{user_id}:{message.chat.id}:{message.message_id}".encode()
        ).hexdigest()
        try:
            if not await self.limiter.allow_direct_lookup(user_id):
                DIRECT_REQUESTS.labels("rate_limited").inc()
                return
            if short_url is not None:
                direct = await self.short_links.resolve(short_url)
            elif soundcloud_short_url is not None:
                direct = await self.soundcloud_short_links.resolve(soundcloud_short_url)
            assert direct is not None
            track = await self.direct.resolve(direct)
        except DirectMetadataInvalid, ValidationError:
            DIRECT_REQUESTS.labels("invalid_metadata").inc()
            await message.answer(
                "не удалось получить одиночный трек длительностью от 30 до 1200 секунд"
            )
            return
        except DirectMetadataBusy:
            DIRECT_REQUESTS.labels("busy").inc()
            await message.answer("источник временно занят. попробуй позже")
            return
        except (RedisError, SQLAlchemyError, OSError, TimeoutError) as error:
            DIRECT_REQUESTS.labels("unavailable").inc()
            logger.error(
                "direct track admission failed", extra={"error_type": type(error).__name__}
            )
            await message.answer("загрузка временно недоступна")
            return
        except Exception as error:
            DIRECT_REQUESTS.labels("provider_error").inc()
            logger.warning(
                "direct metadata lookup failed", extra={"error_type": type(error).__name__}
            )
            await message.answer("не удалось получить данные трека")
            return
        DIRECT_REQUESTS.labels("ok").inc()
        await self._schedule_download(
            message, user_id, "", 0, track, request_key=request_key, dedupe_active_track=True
        )

    async def _search_cached(self, query: str) -> list[Track] | None:
        limit = self.settings.max_search_results
        tracks = await self.cache.get(query, limit)
        if tracks is not None:
            SEARCH_CACHE.labels("hit").inc()
            return tracks
        SEARCH_CACHE.labels("miss").inc()
        token = await self.cache.acquire_fill(query, limit)
        if token is None:
            return await self.cache.wait_for_fill(
                query, limit, self.settings.search_timeout_seconds + 1
            )
        try:
            tracks = await self.cache.get(query, limit)
            if tracks is not None:
                return tracks
            if not await self.limiter.allow_upstream_search(
                self.settings.upstream_search_per_second
            ):
                SEARCH_REQUESTS.labels("upstream_limited").inc()
                return None
            started = monotonic()
            try:
                tracks = await self.search.search(query, limit)
            except SearchBusyError:
                return None
            finally:
                SEARCH_LATENCY.observe(monotonic() - started)
            await self.cache.set(query, limit, tracks)
            return tracks
        finally:
            await self.cache.release_fill(query, limit, token)

    async def on_callback(self, callback: CallbackQuery) -> None:
        try:
            if not await self.limiter.allow_callback(callback.from_user.id):
                CALLBACK_REQUESTS.labels("rate_limited").inc()
                return
        except RedisError:
            CALLBACK_REQUESTS.labels("redis_error").inc()
            return
        if (
            callback.data is None
            or not isinstance(callback.message, Message)
            or callback.message.chat.type != ChatType.PRIVATE
        ):
            await callback.answer("результат недоступен")
            return
        match = _RESULT_CALLBACK.fullmatch(callback.data)
        if match is None:
            CALLBACK_REQUESTS.labels("unknown").inc()
            await callback.answer("неизвестное действие")
            return
        try:
            track = await self.results.get(
                match.group(2), int(match.group(3)), callback.from_user.id
            )
        except RedisError:
            CALLBACK_REQUESTS.labels("redis_error").inc()
            await callback.answer("результат временно недоступен", show_alert=True)
            return
        if track is None:
            CALLBACK_REQUESTS.labels("expired").inc()
            await callback.answer("результат устарел. повтори поиск", show_alert=True)
            return
        CALLBACK_REQUESTS.labels(match.group(1)).inc()
        await callback.answer("проверяю очередь" if match.group(1) == "download" else None)
        if match.group(1) == "download":
            await self._schedule_download(
                callback.message,
                callback.from_user.id,
                match.group(2),
                int(match.group(3)),
                track,
            )
            return
        caption, markup = track_detail_view(track, match.group(2), int(match.group(3)))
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

    async def _schedule_download(
        self,
        message: Message,
        user_id: int,
        token: str,
        index: int,
        track: Track,
        request_key: str | None = None,
        dedupe_active_track: bool = False,
    ) -> None:
        if request_key is None:
            request_key = hashlib.sha256(f"{user_id}:{token}:{index}".encode()).hexdigest()
        try:
            await asyncio.wait_for(self._enqueue_slots.acquire(), timeout=0.1)
        except TimeoutError:
            DOWNLOAD_ENQUEUE.labels("busy").inc()
            await message.answer("очередь загрузки занята. попробуй позже")
            return
        reserved = False
        try:
            existing = await asyncio.wait_for(
                get_download_status(self.sessions, request_key),
                timeout=_DOWNLOAD_STATUS_TIMEOUT_SECONDS,
            )
            if existing is not None:
                status_text = {
                    "sent": "mp3 уже отправлен",
                    "failed": (
                        "загрузка не удалась. пришли ссылку еще раз"
                        if track.direct
                        else "загрузка не удалась. повтори поиск"
                    ),
                    "pending": "задание уже принято",
                    "processing": "задание уже обрабатывается",
                    "delivery_unknown": "статус отправки неизвестен. проверь чат перед повтором",
                }
                await message.answer(status_text[existing])
                return
            admission = await self.limiter.reserve_download(user_id, request_key)
            if admission == 2:
                DOWNLOAD_ENQUEUE.labels("duplicate").inc()
                await message.answer("запрос уже обрабатывается")
                return
            if admission != 1:
                DOWNLOAD_ENQUEUE.labels("rate_limited").inc()
                await message.answer("лимит загрузок исчерпан. попробуй позже")
                return
            reserved = True
            enqueue = (
                enqueue_download(
                    self.sessions,
                    request_key,
                    user_id,
                    message.chat.id,
                    track,
                    dedupe_active_track=True,
                )
                if dedupe_active_track
                else enqueue_download(self.sessions, request_key, user_id, message.chat.id, track)
            )
            job = await asyncio.wait_for(enqueue, timeout=_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS)
            DOWNLOAD_ENQUEUE.labels("ok" if job.created else "duplicate").inc()
            if job.created:
                reserved = False
                await message.answer("задание принято. mp3 придет после обработки")
            else:
                await self._refund_download(user_id, request_key)
                reserved = False
                await message.answer(
                    (
                        "загрузка не удалась. пришли ссылку еще раз"
                        if track.direct
                        else "загрузка не удалась. повтори поиск"
                    )
                    if job.status == "failed"
                    else "статус отправки неизвестен. проверь чат перед повтором"
                    if job.status == "delivery_unknown"
                    else "задание уже принято"
                )
        except DownloadQueueFull:
            if reserved:
                await self._refund_download(user_id, request_key)
            DOWNLOAD_ENQUEUE.labels("full").inc()
            await message.answer("очередь загрузки занята. попробуй позже")
        except DownloadAdmissionNotStarted:
            if reserved:
                await self._refund_download(user_id, request_key)
            DOWNLOAD_ENQUEUE.labels("error").inc()
            await message.answer("очередь загрузки временно недоступна")
        except RedisError:
            DOWNLOAD_ENQUEUE.labels("redis_error").inc()
            await message.answer("очередь загрузки временно недоступна")
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            # commit outcome may be unknown; the reservation expires after 300 seconds
            DOWNLOAD_ENQUEUE.labels("error").inc()
            logger.error("download enqueue failed", extra={"error_type": type(error).__name__})
            await message.answer("очередь загрузки временно недоступна")
        finally:
            self._enqueue_slots.release()

    async def _refund_download(self, user_id: int, request_key: str) -> None:
        try:
            await self.limiter.release_download(user_id, request_key)
        except RedisError:
            logger.error("download reservation release failed")

    async def run_polling(self) -> None:
        try:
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
