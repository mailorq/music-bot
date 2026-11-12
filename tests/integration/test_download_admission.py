import asyncio
import os
import uuid
from contextlib import AsyncExitStack

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, update

from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadJob,
    DownloadQueueFull,
    DownloadRequestAlias,
    EnqueuedDownload,
    create_async_sessions,
    enqueue_download,
)
from music_bot.storage.redis import RateLimiter

pytestmark = pytest.mark.integration


async def test_pending_job_bounds_aliases_and_keeps_existing_replays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("music_bot.storage.postgres._MAX_DOWNLOAD_ALIASES", 2, raising=False)
    user_id = uuid.uuid4().int % 10**12
    keys = [uuid.uuid4().hex for _ in range(4)]
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        title="Sample",
        artist="Sample",
        duration_seconds=180,
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        direct=True,
    )
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])

    async def enqueue(key: str) -> EnqueuedDownload:
        return await enqueue_download(
            sessions, key, user_id, user_id, track, dedupe_active_track=True
        )

    try:
        parent = await enqueue(keys[0])
        assert parent.created
        results = await asyncio.gather(*(enqueue(key) for key in keys[1:]), return_exceptions=True)
        assert sum(isinstance(result, DownloadQueueFull) for result in results) == 1
        async with sessions() as session:
            aliases = list(
                await session.scalars(
                    select(DownloadRequestAlias.request_key).where(
                        DownloadRequestAlias.job_id == parent.id
                    )
                )
            )
        assert len(aliases) == 2
        for key in aliases:
            result = await enqueue(key)
            assert not result.created and result.id == parent.id
    finally:
        try:
            async with sessions.begin() as session:
                await session.execute(delete(DownloadJob).where(DownloadJob.user_id == user_id))
        finally:
            await engine.dispose()


@pytest.mark.parametrize("same_request", [True, False])
async def test_concurrent_admission_spends_one_quota_and_persists_one_job(
    same_request: bool,
) -> None:
    user_id = uuid.uuid4().int % 10**12
    keys = [uuid.uuid4().hex, uuid.uuid4().hex]
    if same_request:
        keys[1] = keys[0]
    probe_keys = [uuid.uuid4().hex, uuid.uuid4().hex]
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Example Song",
        artist="Example Artist",
        url="https://music.youtube.com/watch?v=sample",
        duration_seconds=180,
        direct=True,
    )
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        redis = await stack.enter_async_context(Redis.from_url(os.environ["TEST_REDIS_URL"]))
        limiter = RateLimiter(redis)
        redis_keys = [
            *limiter._download_keys(user_id),
            *(f"rate:download:reservation:{key}" for key in [*keys, *probe_keys]),
        ]
        await redis.delete(*redis_keys)
        service = DownloadAdmission(sessions, limiter)
        try:
            outcomes = await asyncio.gather(
                *(
                    service.admit(
                        user_id=user_id,
                        chat_id=user_id,
                        request_key=key,
                        track=track,
                        dedupe_active_track=True,
                    )
                    for key in keys
                )
            )
            assert sum(result.kind == "created" for result in outcomes) == 1
            loser = next(result for result in outcomes if result.kind != "created")
            assert loser.kind in ({"existing", "in_flight"} if same_request else {"duplicate"})
            async with sessions() as session:
                jobs = list(
                    await session.scalars(select(DownloadJob).where(DownloadJob.user_id == user_id))
                )
            assert len(jobs) == 1
            async with sessions() as session:
                aliases = list(
                    await session.scalars(
                        select(DownloadRequestAlias).where(
                            DownloadRequestAlias.job_id == jobs[0].id
                        )
                    )
                )
            assert len(aliases) == (0 if same_request else 1)
            assert jobs[0].status == "pending"
            assert jobs[0].next_dispatch_at is not None
            created_index = next(
                index for index, result in enumerate(outcomes) if result.kind == "created"
            )
            created_key = keys[created_index]
            assert await service.admit(
                user_id=user_id,
                chat_id=user_id,
                request_key=created_key,
                track=track,
                dedupe_active_track=True,
            ) == AdmissionResult("existing", "pending")
            assert await limiter.reserve_download(user_id, probe_keys[0]) == 1
            assert await limiter.reserve_download(user_id, probe_keys[1]) == 0
            assert engine.pool.checkedout() == 0
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(DownloadJob).where(DownloadJob.user_id == user_id))
            async with sessions() as session:
                assert (
                    await session.scalar(
                        select(DownloadRequestAlias.request_key).where(
                            DownloadRequestAlias.request_key.in_(keys)
                        )
                    )
                    is None
                )
            await redis.delete(*redis_keys)


@pytest.mark.parametrize(
    "terminal_status,error_code,expected",
    [
        ("sent", None, "sent"),
        ("failed", "source_error", "failed"),
        ("failed", "delivery_unknown", "delivery_unknown"),
        ("failed", "no_size_reduction", "no_size_reduction"),
    ],
)
async def test_active_duplicate_replay_keeps_terminal_identity(
    terminal_status: str, error_code: str | None, expected: str
) -> None:
    user_id = uuid.uuid4().int % 10**12
    keys = [uuid.uuid4().hex for _ in range(3)]
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        title="Sample",
        artist="Sample",
        duration_seconds=180,
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        direct=True,
    )
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        redis = await stack.enter_async_context(Redis.from_url(os.environ["TEST_REDIS_URL"]))
        limiter = RateLimiter(redis)
        service = DownloadAdmission(sessions, limiter)
        redis_keys = [
            *limiter._download_keys(user_id),
            *(f"rate:download:reservation:{key}" for key in keys),
        ]
        await redis.delete(*redis_keys)

        async def admit(key: str) -> AdmissionResult:
            return await service.admit(
                user_id=user_id,
                chat_id=user_id,
                request_key=key,
                track=track,
                dedupe_active_track=True,
            )

        try:
            assert (await admit(keys[0])).kind == "created"
            assert (await admit(keys[1])).kind == "duplicate"
            async with sessions.begin() as session:
                await session.execute(
                    update(DownloadJob)
                    .where(DownloadJob.user_id == user_id)
                    .values(status=terminal_status, error_code=error_code)
                )
            assert await admit(keys[1]) == AdmissionResult("existing", expected)
            locked_replay = await enqueue_download(
                sessions, keys[1], user_id, user_id, track, dedupe_active_track=True
            )
            assert not locked_replay.created and locked_replay.status == expected
            assert (await admit(keys[2])).kind == "created"
            async with sessions() as session:
                rows = list(
                    await session.scalars(select(DownloadJob).where(DownloadJob.user_id == user_id))
                )
            assert len(rows) == 2
            assert engine.pool.checkedout() == 0
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(DownloadJob).where(DownloadJob.user_id == user_id))
            await redis.delete(*redis_keys)
