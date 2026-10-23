import asyncio
import os
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import delete, select, update

from music_bot.jobs.admission import DownloadAdmission
from music_bot.media.contracts import AudioFormat, MediaOptions, OutputMode, PreparedMedia
from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadJob,
    claim_download,
    compact_download_source,
    create_async_sessions,
    create_sync_sessions,
    enqueue_download,
    finish_download,
    mark_delivery_started,
)
from music_bot.storage.redis import RateLimiter

pytestmark = pytest.mark.integration


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )


async def test_active_profiles_are_distinct_and_legacy_options_are_canonical() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    user = uuid.uuid4().int % 10**12
    try:
        legacy = await enqueue_download(sessions, uuid.uuid4().hex, user, user, _track(), True)
        auto = MediaOptions(mode=OutputMode.AUTO, policy_version=1)
        second = await enqueue_download(
            sessions, uuid.uuid4().hex, user, user, _track(), True, auto
        )
        repeated = await enqueue_download(
            sessions, uuid.uuid4().hex, user, user, _track(), True, auto
        )
        assert legacy.id != second.id == repeated.id and not repeated.created
        async with sessions() as session:
            row = await session.get(DownloadJob, legacy.id)
            assert row is not None and row.media_options == {}
        assert engine.pool.checkedout() == 0
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.user_id == user))
        await engine.dispose()


async def test_compact_authorization_replay_quota_and_attempt_fencing() -> None:
    user = uuid.uuid4().int % 10**12
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        redis = await stack.enter_async_context(Redis.from_url(os.environ["TEST_REDIS_URL"]))
        limiter = RateLimiter(redis)
        before = set(await redis.keys("rate:download:reservation:*"))
        try:
            parent = await enqueue_download(
                sessions,
                uuid.uuid4().hex,
                user,
                user,
                _track(),
                media_options=MediaOptions(mode=OutputMode.AUTO, policy_version=1),
            )
            with sync() as session:
                claimed = claim_download(session, parent.id)
            assert claimed is not None
            prepared = PreparedMedia(
                format=AudioFormat.MP3,
                codec="mp3",
                duration_seconds=30.0,
                sample_rate=48000,
                channels=2,
                size_bytes=2000000,
                processing="copy",
                reason="preserved",
                mode=OutputMode.AUTO,
            )
            with sync() as session, pytest.raises(RuntimeError, match="expired"):
                mark_delivery_started(session, parent.id, claimed.attempts + 1, prepared)
            with sync() as session:
                mark_delivery_started(session, parent.id, claimed.attempts, prepared)
            assert await compact_download_source(sessions, parent.id, user, user) is None
            with sync() as session:
                finish_download(session, parent.id, claimed.attempts, "confirmed-file")
            for owner, chat in [(user + 1, user), (user, user + 1)]:
                assert await compact_download_source(sessions, parent.id, owner, chat) is None
            source = await compact_download_source(sessions, parent.id, user, user)
            assert source is not None and source[1].compact_reference_bytes == 2000000
            service = DownloadAdmission(sessions, limiter)
            outcomes = await asyncio.gather(
                *(
                    service.admit_compact(user_id=user, chat_id=user, parent_id=parent.id)
                    for _ in range(2)
                )
            )
            assert sum(result.kind == "created" for result in outcomes) == 1
            assert all(result.kind in {"created", "existing", "in_flight"} for result in outcomes)
            assert (
                await service.admit_compact(user_id=user, chat_id=user, parent_id=parent.id)
            ).kind == "existing"
            async with sessions() as session:
                rows = list(
                    await session.scalars(select(DownloadJob).where(DownloadJob.user_id == user))
                )
                assert len(rows) == 2
                assert (
                    next(row for row in rows if row.id != parent.id).media_options["mode"]
                    == "compact"
                )
            first_probe, second_probe = uuid.uuid4().hex, uuid.uuid4().hex
            assert await limiter.reserve_download(user, first_probe) == 1
            assert await limiter.reserve_download(user, second_probe) == 0
            async with sessions.begin() as session:
                await session.execute(
                    update(DownloadJob)
                    .where(DownloadJob.id == parent.id)
                    .values(updated_at=datetime.now(UTC) - timedelta(days=8))
                )
            assert await compact_download_source(sessions, parent.id, user, user) is None
            assert engine.pool.checkedout() == 0
        finally:
            async with sessions.begin() as session:
                await session.execute(delete(DownloadJob).where(DownloadJob.user_id == user))
            added = set(await redis.keys("rate:download:reservation:*")) - before
            await redis.delete(*limiter._download_keys(user), *added)
            sync.kw["bind"].dispose()
