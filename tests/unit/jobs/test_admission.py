import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from music_bot.jobs import admission
from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadAdmissionNotStarted,
    DownloadQueueFull,
    EnqueuedDownload,
)
from music_bot.storage.redis import RateLimiter


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    status = AsyncMock(return_value=None)
    enqueue = AsyncMock(return_value=EnqueuedDownload(uuid.uuid4(), "pending", True))
    limiter = AsyncMock(spec=RateLimiter)
    limiter.reserve_download.return_value = 1
    monkeypatch.setattr(admission, "get_download_status", status)
    monkeypatch.setattr(admission, "enqueue_download", enqueue)
    sessions = Mock()
    return SimpleNamespace(
        service=DownloadAdmission(sessions, limiter, max_concurrent=1),
        sessions=sessions,
        status=status,
        enqueue=enqueue,
        limiter=limiter,
        request={
            "user_id": 42,
            "chat_id": 43,
            "request_key": "a" * 64,
            "track": Track(
                provider=Provider.YOUTUBE_MUSIC,
                provider_id="sample",
                title="Example Song",
                artist="Example Artist",
                url="https://music.youtube.com/watch?v=sample",
                duration_seconds=180,
            ),
        },
    )


@pytest.mark.parametrize("status", ["pending", "processing", "sent", "failed", "delivery_unknown"])
async def test_existing_job_skips_reservation_and_insert(
    flow: SimpleNamespace, status: str
) -> None:
    flow.status.return_value = status

    assert await flow.service.admit(**flow.request) == AdmissionResult("existing", status)

    flow.limiter.reserve_download.assert_not_awaited()
    flow.limiter.release_download.assert_not_awaited()
    flow.enqueue.assert_not_awaited()


@pytest.mark.parametrize("reservation,kind", [(0, "rate_limited"), (2, "in_flight")])
async def test_reservation_rejection_never_inserts_or_refunds(
    flow: SimpleNamespace, reservation: int, kind: str
) -> None:
    flow.limiter.reserve_download.return_value = reservation

    result = await flow.service.admit(**flow.request)

    assert result.kind == kind
    flow.enqueue.assert_not_awaited()
    flow.limiter.release_download.assert_not_awaited()


async def test_created_job_preserves_quota_and_passes_active_track_dedup(
    flow: SimpleNamespace,
) -> None:
    result = await flow.service.admit(**flow.request, dedupe_active_track=True)

    assert result == AdmissionResult("created", "pending")
    flow.enqueue.assert_awaited_once_with(
        flow.sessions,
        flow.request["request_key"],
        42,
        43,
        flow.request["track"],
        dedupe_active_track=True,
        media_options=admission.LEGACY_OPTIONS,
    )
    flow.limiter.release_download.assert_not_awaited()


@pytest.mark.parametrize("status", ["processing", "failed", "delivery_unknown"])
async def test_database_duplicate_refunds_new_reservation_once(
    flow: SimpleNamespace, status: str
) -> None:
    flow.enqueue.return_value = EnqueuedDownload(uuid.uuid4(), status, False)

    assert await flow.service.admit(**flow.request) == AdmissionResult("duplicate", status)

    flow.limiter.release_download.assert_awaited_once_with(42, flow.request["request_key"])


@pytest.mark.parametrize(
    "error,kind", [(DownloadQueueFull(), "full"), (DownloadAdmissionNotStarted(), "unavailable")]
)
async def test_confirmed_rejection_refunds_quota(
    flow: SimpleNamespace, error: Exception, kind: str
) -> None:
    flow.enqueue.side_effect = error

    assert (await flow.service.admit(**flow.request)).kind == kind

    flow.limiter.release_download.assert_awaited_once_with(42, flow.request["request_key"])


@pytest.mark.parametrize("error", [SQLAlchemyError("commit failed"), OSError(), TimeoutError()])
async def test_ambiguous_insert_failure_preserves_reservation(
    flow: SimpleNamespace, error: Exception
) -> None:
    flow.enqueue.side_effect = error

    assert await flow.service.admit(**flow.request) == AdmissionResult("unavailable")

    flow.limiter.release_download.assert_not_awaited()


async def test_reservation_redis_failure_never_inserts(flow: SimpleNamespace) -> None:
    flow.limiter.reserve_download.side_effect = RedisError("unavailable")

    assert await flow.service.admit(**flow.request) == AdmissionResult("unavailable")

    flow.enqueue.assert_not_awaited()
    flow.limiter.release_download.assert_not_awaited()


async def test_refund_failure_preserves_known_database_outcome(flow: SimpleNamespace) -> None:
    flow.enqueue.return_value = EnqueuedDownload(uuid.uuid4(), "processing", False)
    flow.limiter.release_download.side_effect = RedisError("unavailable")

    assert await flow.service.admit(**flow.request) == AdmissionResult("duplicate", "processing")

    flow.limiter.release_download.assert_awaited_once()


@pytest.mark.parametrize("stage", ["status", "enqueue"])
async def test_cancellation_releases_capacity_without_refunding(
    flow: SimpleNamespace, stage: str
) -> None:
    entered = asyncio.Event()

    async def stalled(*args: object, **kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    operation = getattr(flow, stage)
    operation.side_effect = stalled
    pending = asyncio.create_task(flow.service.admit(**flow.request))
    await asyncio.wait_for(entered.wait(), 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    flow.limiter.release_download.assert_not_awaited()
    assert flow.limiter.reserve_download.await_count == (stage == "enqueue")

    operation.side_effect = None
    assert (await flow.service.admit(**flow.request)).kind == "created"


async def test_stalled_status_bounds_admission_and_reuses_capacity(
    flow: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = asyncio.Event()

    async def stalled(*args: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    flow.status.side_effect = stalled
    monkeypatch.setattr(admission, "_DOWNLOAD_STATUS_TIMEOUT_SECONDS", 0.2)
    pending = asyncio.create_task(flow.service.admit(**flow.request))
    await asyncio.wait_for(entered.wait(), 1)
    assert await flow.service.admit(**flow.request) == AdmissionResult("busy")
    assert await pending == AdmissionResult("unavailable")
    flow.limiter.reserve_download.assert_not_awaited()
    flow.status.side_effect = None
    assert (await flow.service.admit(**flow.request)).kind == "created"


async def test_enqueue_timeout_preserves_quota_and_releases_capacity(
    flow: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stalled(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    flow.enqueue.side_effect = stalled
    monkeypatch.setattr(admission, "_DOWNLOAD_ENQUEUE_TIMEOUT_SECONDS", 0.01)

    assert await flow.service.admit(**flow.request) == AdmissionResult("unavailable")

    flow.limiter.release_download.assert_not_awaited()
    flow.enqueue.side_effect = None
    assert (await flow.service.admit(**flow.request)).kind == "created"


async def test_concurrent_replay_inserts_once(flow: SimpleNamespace) -> None:
    flow.service = DownloadAdmission(flow.sessions, flow.limiter, max_concurrent=2)
    entered = asyncio.Event()
    finish = asyncio.Event()
    flow.limiter.reserve_download.side_effect = [1, 2]

    async def enqueue(*args: object, **kwargs: object) -> EnqueuedDownload:
        entered.set()
        await finish.wait()
        return EnqueuedDownload(uuid.uuid4(), "pending", True)

    flow.enqueue.side_effect = enqueue
    pending = asyncio.create_task(flow.service.admit(**flow.request))
    await asyncio.wait_for(entered.wait(), 1)
    assert await flow.service.admit(**flow.request) == AdmissionResult("in_flight")
    finish.set()
    assert (await pending).kind == "created"
    flow.enqueue.assert_awaited_once()
    flow.limiter.release_download.assert_not_awaited()
