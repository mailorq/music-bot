import asyncio
import logging
from dataclasses import dataclass
from typing import Literal

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from music_bot.models import Track
from music_bot.runtime.metrics import DOWNLOAD_ENQUEUE
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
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
    ) -> AdmissionResult:
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.1)
        except TimeoutError:
            DOWNLOAD_ENQUEUE.labels("busy").inc()
            return AdmissionResult("busy")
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
        finally:
            self._slots.release()

    async def _refund(self, user_id: int, request_key: str) -> None:
        try:
            await self._limiter.release_download(user_id, request_key)
        except RedisError:
            logger.error("download reservation release failed")
