import hashlib
import logging
import re
import uuid
from time import monotonic

from aiogram.enums import ChatType, MessageEntityType
from aiogram.types import CallbackQuery, Message
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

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
from music_bot.jobs.admission import DownloadAdmission
from music_bot.media.contracts import LEGACY_OPTIONS, MediaOptions, OutputMode
from music_bot.models import SearchQuery, Track
from music_bot.runtime.metrics import (
    CALLBACK_REQUESTS,
    DIRECT_REQUESTS,
    SEARCH_CACHE,
    SEARCH_LATENCY,
    SEARCH_REQUESTS,
)
from music_bot.storage.redis import RateLimiter, ResultStore, SearchCache

logger = logging.getLogger(__name__)
_RESULT_CALLBACK = re.compile(r"^(view|download|auto):([A-Za-z0-9_-]{12}):([0-9])$")
_COMPACT_CALLBACK = re.compile(r"^compact:([0-9a-f]{32})$")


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
        admission: DownloadAdmission,
    ) -> None:
        self.settings = settings
        self.limiter = limiter
        self.results = results
        self.cache = cache
        self.search = search
        self.direct = direct
        self.short_links = short_links
        self.soundcloud_short_links = soundcloud_short_links
        self.admission = admission

    async def start(self, message: Message) -> None:
        if message.chat.type != ChatType.PRIVATE or message.from_user is None:
            return
        try:
            if not await self.limiter.allow_message(message.from_user.id):
                return
        except RedisError:
            logger.error("redis unavailable during start")
            return
        await message.answer("Send a song title or a link to a single track.")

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
            await message.answer("Send a song title or a track link as text.")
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
            await message.answer(
                "Send a song title (2-100 characters, no emojis) or a supported track link."
            )
            return
        try:
            if not await self.limiter.allow_search(message.from_user.id):
                SEARCH_REQUESTS.labels("rate_limited").inc()
                return
            tracks = await self._search_cached(query)
            if tracks is None:
                SEARCH_REQUESTS.labels("busy").inc()
                await message.answer("Search is busy. Please try again shortly.")
                return
            if not tracks:
                SEARCH_REQUESTS.labels("empty").inc()
                await message.answer("No tracks found. Try a different title.")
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
                await message.answer("Search is temporarily unavailable. Please try again later.")
                return
            SEARCH_REQUESTS.labels("ok").inc()
        except RedisError:
            SEARCH_REQUESTS.labels("redis_error").inc()
            logger.error("redis unavailable during search")
            await message.answer("Search is temporarily unavailable. Please try again later.")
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
                "Could not find a single track between 30 seconds and 20 minutes long."
            )
            return
        except DirectMetadataBusy:
            DIRECT_REQUESTS.labels("busy").inc()
            await message.answer("This source is busy. Please try again later.")
            return
        except (RedisError, SQLAlchemyError, OSError, TimeoutError) as error:
            DIRECT_REQUESTS.labels("unavailable").inc()
            logger.error(
                "direct track admission failed", extra={"error_type": type(error).__name__}
            )
            await message.answer("Downloads are temporarily unavailable. Please try again later.")
            return
        except Exception as error:
            DIRECT_REQUESTS.labels("provider_error").inc()
            logger.warning(
                "direct metadata lookup failed", extra={"error_type": type(error).__name__}
            )
            await message.answer("Could not retrieve the track details. Please try again later.")
            return
        DIRECT_REQUESTS.labels("ok").inc()
        await self._schedule_download(
            message,
            user_id,
            "",
            0,
            track,
            request_key=request_key,
            dedupe_active_track=True,
            media_options=self._automatic_options(),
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
            await callback.answer("This result is unavailable.")
            return
        match = _RESULT_CALLBACK.fullmatch(callback.data)
        compact = _COMPACT_CALLBACK.fullmatch(callback.data)
        if compact is not None:
            await callback.answer("Checking the download queue...")
            result = await self.admission.admit_compact(
                user_id=callback.from_user.id,
                chat_id=callback.message.chat.id,
                parent_id=uuid.UUID(hex=compact.group(1)),
            )
            await callback.message.answer(_admission_text(result.kind, result.status, direct=False))
            return
        if match is None:
            CALLBACK_REQUESTS.labels("unknown").inc()
            await callback.answer("Unknown action.")
            return
        try:
            track = await self.results.get(
                match.group(2), int(match.group(3)), callback.from_user.id
            )
        except RedisError:
            CALLBACK_REQUESTS.labels("redis_error").inc()
            await callback.answer(
                "This result is temporarily unavailable. Please try again later.", show_alert=True
            )
            return
        if track is None:
            CALLBACK_REQUESTS.labels("expired").inc()
            await callback.answer("This result has expired. Please search again.", show_alert=True)
            return
        CALLBACK_REQUESTS.labels(match.group(1)).inc()
        await callback.answer(
            "Checking the download queue..." if match.group(1) in {"download", "auto"} else None
        )
        if match.group(1) in {"download", "auto"}:
            await self._schedule_download(
                callback.message,
                callback.from_user.id,
                match.group(2),
                int(match.group(3)),
                track,
                media_options=self._automatic_options()
                if match.group(1) == "auto"
                else LEGACY_OPTIONS,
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
        media_options: MediaOptions = LEGACY_OPTIONS,
    ) -> None:
        if request_key is None:
            identity = f"{user_id}:{token}:{index}"
            if media_options.mode is not OutputMode.LEGACY_MP3:
                identity = f"{media_options.mode.value}:{media_options.policy_version}:{identity}"
            request_key = hashlib.sha256(identity.encode()).hexdigest()
        result = await self.admission.admit(
            user_id=user_id,
            chat_id=message.chat.id,
            track=track,
            request_key=request_key,
            dedupe_active_track=dedupe_active_track,
            media_options=media_options,
        )
        await message.answer(_admission_text(result.kind, result.status, direct=track.direct))

    def _automatic_options(self) -> MediaOptions:
        return MediaOptions(
            mode=OutputMode.AUTO, policy_version=1, flac_enabled=self.settings.flac_delivery_enabled
        )


def _admission_text(kind: str, status: str | None, *, direct: bool) -> str:
    unavailable = "The download queue is temporarily unavailable. Please try again later."
    if kind in {"existing", "duplicate"}:
        if kind == "duplicate" and status in {"pending", "processing", "sent"}:
            return "This download has already been requested."
        statuses = {
            "no_size_reduction": (
                "The original audio is already compact. No additional file was sent."
            ),
            "failed": "Download failed. Please send the link again."
            if direct
            else "Download failed. Please search again.",
            "delivery_unknown": (
                "Delivery could not be confirmed. Check this chat before trying again."
            ),
            "sent": "The audio has already been sent.",
            "pending": "This download has already been requested.",
            "processing": "Your download is being processed.",
        }
        return statuses.get(status or "", unavailable)
    return {
        "busy": "The download queue is busy. Please try again later.",
        "full": "The download queue is busy. Please try again later.",
        "in_flight": "Your request is already being processed.",
        "rate_limited": "You've reached the download limit. Please try again later.",
        "created": "Download queued. You'll receive the audio when it's ready.",
        "unavailable": unavailable,
        "expired": "This download option is unavailable or has expired.",
    }[kind]
