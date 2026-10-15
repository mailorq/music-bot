import asyncio
import hashlib
import logging
import re
from time import monotonic

from aiogram.enums import ChatType, MessageEntityType
from aiogram.types import CallbackQuery, Message
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from music_bot.bot.views import search_results_view, track_detail_view
from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid, DirectResolver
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
from music_bot.models import SearchQuery, Track
from music_bot.runtime.metrics import (
    CALLBACK_REQUESTS,
    DIRECT_REQUESTS,
    DOWNLOAD_ENQUEUE,
    SEARCH_CACHE,
    SEARCH_LATENCY,
    SEARCH_REQUESTS,
)
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
    enqueue_download,
    get_download_status,
)
from music_bot.storage.redis import RateLimiter, ResultStore, SearchCache

logger = logging.getLogger(__name__)
_RESULT_CALLBACK = re.compile(r"^(view|download):([A-Za-z0-9_-]{12}):([0-9])$")
_DOWNLOAD_STATUS_TIMEOUT_SECONDS = 2.0
_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS = 3.0


class BotHandlers:
    def __init__(
        self,
        *,
        settings: Settings,
        limiter: RateLimiter,
        results: ResultStore,
        cache: SearchCache,
        search: SearchService,
        direct: DirectResolver,
        short_links: SpotifyShortResolver,
        soundcloud_short_links: SoundcloudShortResolver,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self.settings = settings
        self.limiter = limiter
        self.results = results
        self.cache = cache
        self.search = search
        self.direct = direct
        self.short_links = short_links
        self.soundcloud_short_links = soundcloud_short_links
        self.sessions = sessions
        self._enqueue_slots = asyncio.Semaphore(8)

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
