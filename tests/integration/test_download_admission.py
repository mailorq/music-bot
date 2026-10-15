import asyncio
import os
import uuid
from contextlib import AsyncExitStack

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select

from music_bot.jobs.admission import AdmissionResult, DownloadAdmission
from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadJob, create_async_sessions
from music_bot.storage.redis import RateLimiter

pytestmark = pytest.mark.integration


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
            await redis.delete(*redis_keys)
