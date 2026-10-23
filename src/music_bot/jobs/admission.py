import asyncio
import hashlib
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Literal

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from music_bot.media.contracts import LEGACY_OPTIONS, MediaOptions
from music_bot.models import Track
from music_bot.runtime.metrics import DOWNLOAD_ENQUEUE
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
    compact_download_source,
    enqueue_download,
    get_download_status,
)
from music_bot.storage.redis import RateLimiter

logger = logging.getLogger(__name__)
_DOWNLOAD_STATUS_TIMEOUT_SECONDS = 2.0
_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    kind: Literal[
        "busy",
        "existing",
        "in_flight",
        "rate_limited",
        "created",
        "duplicate",
        "full",
        "unavailable",
        "expired",
    ]
    status: str | None = None


class DownloadAdmission:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        limiter: RateLimiter,
        *,
        max_concurrent: int = 8,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError("admission concurrency must be positive")
        self._sessions = sessions
        self._limiter = limiter
        self._slots = asyncio.Semaphore(max_concurrent)

    async def admit(
        self,
        *,
        user_id: int,
        chat_id: int,
        track: Track,
        request_key: str,
        dedupe_active_track: bool = False,
        media_options: MediaOptions = LEGACY_OPTIONS,
    ) -> AdmissionResult:
        async with self._capacity() as admitted:
            if not admitted:
                return AdmissionResult("busy")
            return await self._admit(
                user_id=user_id,
                chat_id=chat_id,
                track=track,
                request_key=request_key,
                dedupe_active_track=dedupe_active_track,
                media_options=media_options,
            )

    @asynccontextmanager
    async def _capacity(self) -> AsyncIterator[bool]:
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.1)
        except TimeoutError:
            DOWNLOAD_ENQUEUE.labels("busy").inc()
            yield False
            return
        try:
            yield True
        finally:
            self._slots.release()

    async def _admit(
        self,
        *,
        user_id: int,
        chat_id: int,
        track: Track,
        request_key: str,
        dedupe_active_track: bool = False,
        media_options: MediaOptions = LEGACY_OPTIONS,
    ) -> AdmissionResult:
        reserved = False
        try:
            existing = await asyncio.wait_for(
                get_download_status(self._sessions, request_key),
                timeout=_DOWNLOAD_STATUS_TIMEOUT_SECONDS,
            )
            if existing is not None:
                return AdmissionResult("existing", existing)
            reservation = await self._limiter.reserve_download(user_id, request_key)
            if reservation == 2:
                DOWNLOAD_ENQUEUE.labels("duplicate").inc()
                return AdmissionResult("in_flight")
            if reservation != 1:
                DOWNLOAD_ENQUEUE.labels("rate_limited").inc()
                return AdmissionResult("rate_limited")
            reserved = True
            job = await asyncio.wait_for(
                enqueue_download(
                    self._sessions,
                    request_key,
                    user_id,
                    chat_id,
                    track,
                    dedupe_active_track=dedupe_active_track,
                    media_options=media_options,
                ),
                timeout=_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS,
            )
            DOWNLOAD_ENQUEUE.labels("ok" if job.created else "duplicate").inc()
            if job.created:
                return AdmissionResult("created", job.status)
            await self._refund(user_id, request_key)
            return AdmissionResult("duplicate", job.status)
        except DownloadQueueFull:
            if reserved:
                await self._refund(user_id, request_key)
            DOWNLOAD_ENQUEUE.labels("full").inc()
            return AdmissionResult("full")
        except DownloadAdmissionNotStarted:
            if reserved:
                await self._refund(user_id, request_key)
            DOWNLOAD_ENQUEUE.labels("error").inc()
            return AdmissionResult("unavailable")
        except RedisError:
            DOWNLOAD_ENQUEUE.labels("redis_error").inc()
            return AdmissionResult("unavailable")
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            # commit outcome may be unknown; the reservation expires after 300 seconds
            DOWNLOAD_ENQUEUE.labels("error").inc()
            logger.error("download enqueue failed", extra={"error_type": type(error).__name__})
            return AdmissionResult("unavailable")

    async def admit_compact(
        self, *, user_id: int, chat_id: int, parent_id: uuid.UUID
    ) -> AdmissionResult:
        async with self._capacity() as admitted:
            if not admitted:
                return AdmissionResult("busy")
            try:
                source = await asyncio.wait_for(
                    compact_download_source(self._sessions, parent_id, user_id, chat_id),
                    timeout=_DOWNLOAD_STATUS_TIMEOUT_SECONDS,
                )
            except SQLAlchemyError, OSError, TimeoutError:
                return AdmissionResult("unavailable")
            if source is None:
                return AdmissionResult("expired")
            track, options = source
            request_key = hashlib.sha256(
                f"compact:1:{user_id}:{parent_id.hex}".encode()
            ).hexdigest()
            return await self._admit(
                user_id=user_id,
                chat_id=chat_id,
                track=track,
                request_key=request_key,
                media_options=options,
            )

    async def _refund(self, user_id: int, request_key: str) -> None:
        try:
            await self._limiter.release_download(user_id, request_key)
        except RedisError:
            logger.error("download reservation release failed")
