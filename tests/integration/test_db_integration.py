import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import orjson
import pytest
from sqlalchemy import delete, select, update

from music_bot.models import CatalogMetadata, Provider, Track
from music_bot.storage.postgres import (
    DownloadJob,
    DownloadQueueFull,
    claim_download,
    create_async_sessions,
    create_sync_sessions,
    due_downloads,
    enqueue_download,
    fail_download,
    finish_download,
    purge_terminal_downloads,
    retry_dispatch,
)

pytestmark = pytest.mark.integration


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )


async def test_catalog_snapshot_survives_jsonb_and_worker_claim() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    track = _track().model_copy(
        update={
            "metadata": CatalogMetadata(
                artists=("Oasis", "Guest"),
                album="Catalog album",
                album_artists=("Various Artists",),
                release_date="1995-10",
                track_number=3,
                disc_number=1,
                explicit=False,
            ),
            "isrc": "GBABC9500001",
        }
    )
    try:
        queued = await enqueue_download(sessions, key, 5512, 5512, track)
        with sync_sessions() as session:
            claimed = claim_download(session, queued.id)
            assert claimed is not None
            restored = Track.model_validate_json(orjson.dumps(claimed.track_data))
        assert restored == track
        assert restored.metadata is not None and restored.metadata.release_date == "1995-10"
        assert restored.metadata.artists == ("Oasis", "Guest") and restored.isrc == "GBABC9500001"
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_concurrent_enqueue_and_claim_preserve_single_job() -> None:
    async_url = os.environ["TEST_DATABASE_URL"]
    sync_url = os.environ["TEST_DATABASE_SYNC_URL"]
    async_sessions, engine = create_async_sessions(async_url)
    sync_sessions = create_sync_sessions(sync_url)
    request_key = uuid.uuid4().hex
    try:
        jobs = await asyncio.gather(
            *(enqueue_download(async_sessions, request_key, 42, 42, _track()) for _ in range(2))
        )
        assert jobs[0].id == jobs[1].id
        assert sum(job.created for job in jobs) == 1

        def claim() -> DownloadJob | None:
            with sync_sessions() as session:
                return claim_download(session, jobs[0].id)

        claimed = await asyncio.gather(asyncio.to_thread(claim), asyncio.to_thread(claim))
        winners = [job for job in claimed if job is not None]
        assert len(winners) == 1
        attempt = winners[0].attempts

        with sync_sessions() as session, pytest.raises(RuntimeError, match="claim expired"):
            finish_download(session, jobs[0].id, attempt - 1, "stale-file")
        with sync_sessions() as session:
            finish_download(session, jobs[0].id, attempt, "file-id")
        async with async_sessions() as session:
            job = await session.scalar(select(DownloadJob).where(DownloadJob.id == jobs[0].id))
            assert job is not None
            assert job.status == "sent"
            assert job.file_id == "file-id"
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == request_key))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_direct_messages_share_active_job_and_allow_terminal_retry() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    keys = [uuid.uuid4().hex for _ in range(3)]
    track = _track().model_copy(update={"direct": True})
    try:
        jobs = await asyncio.gather(
            *(
                enqueue_download(sessions, key, 9981, 9981, track, dedupe_active_track=True)
                for key in keys[:2]
            )
        )
        assert jobs[0].id == jobs[1].id
        assert sum(job.created for job in jobs) == 1
        async with sessions.begin() as session:
            await session.execute(
                update(DownloadJob).where(DownloadJob.id == jobs[0].id).values(status="failed")
            )
        retry = await enqueue_download(
            sessions, keys[2], 9981, 9981, track, dedupe_active_track=True
        )
        assert retry.created
        assert retry.id != jobs[0].id
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key.in_(keys)))
        await engine.dispose()


async def test_dispatch_rotates_jobs_and_failed_job_cannot_restart() -> None:
    async_sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    keys = [uuid.uuid4().hex for _ in range(2)]
    try:
        jobs = [
            await enqueue_download(async_sessions, key, 100 + index, 100 + index, _track())
            for index, key in enumerate(keys)
        ]
        with sync_sessions() as session:
            first = due_downloads(session, limit=1)
            second = due_downloads(session, limit=1)
        assert len(first) == len(second) == 1
        assert set(first + second) == {job.id for job in jobs}

        async with async_sessions.begin() as session:
            await session.execute(
                update(DownloadJob).where(DownloadJob.id == jobs[0].id).values(status="failed")
            )
        with sync_sessions() as session:
            assert claim_download(session, jobs[0].id) is None
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key.in_(keys)))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_failed_publish_retries_soon_without_reopening_terminal_job() -> None:
    async_sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    try:
        job = await enqueue_download(async_sessions, key, 910, 910, _track())
        with sync_sessions() as session:
            assert job.id in due_downloads(session)
        with sync_sessions() as session:
            retry_dispatch(session, job.id)
        async with async_sessions() as session:
            row = await session.get(DownloadJob, job.id)
            assert row is not None
            assert row.next_dispatch_at <= datetime.now(UTC) + timedelta(seconds=5)
            next_dispatch = row.next_dispatch_at
        async with async_sessions.begin() as session:
            await session.execute(
                update(DownloadJob).where(DownloadJob.id == job.id).values(status="failed")
            )
        with sync_sessions() as session:
            retry_dispatch(session, job.id)
        async with async_sessions() as session:
            row = await session.get(DownloadJob, job.id)
            assert row is not None
            assert row.next_dispatch_at == next_dispatch
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_user_backlog_limit_and_retryable_failure() -> None:
    async_sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    keys = [uuid.uuid4().hex for _ in range(3)]
    try:
        first = await enqueue_download(async_sessions, keys[0], 777, 777, _track())
        await enqueue_download(async_sessions, keys[1], 777, 777, _track())
        with pytest.raises(DownloadQueueFull):
            await enqueue_download(async_sessions, keys[2], 777, 777, _track())
        with sync_sessions() as session:
            claimed = claim_download(session, first.id)
        assert claimed is not None
        with sync_sessions() as session:
            assert fail_download(
                session, first.id, claimed.attempts, "telegram_transient", retry_delay_seconds=300
            )
        with sync_sessions() as session:
            assert claim_download(session, first.id) is None
        with sync_sessions() as session:
            assert first.id not in due_downloads(session)
        async with async_sessions() as session:
            job = await session.get(DownloadJob, first.id)
            assert job is not None
            assert job.status == "pending"
            assert job.next_dispatch_at > job.updated_at
            assert job.available_at == job.next_dispatch_at
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key.in_(keys)))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_exhausted_processing_lease_transitions_once() -> None:
    async_sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    try:
        job = await enqueue_download(async_sessions, key, 777, 777, _track())
        async with async_sessions.begin() as session:
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job.id)
                .values(
                    status="processing",
                    attempts=3,
                    lease_until=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
        with sync_sessions() as session:
            exhausted = claim_download(session, job.id)
        assert exhausted is not None
        assert exhausted.status == "failed"
        assert exhausted.error_code == "attempt_limit"
        with sync_sessions() as session:
            assert claim_download(session, job.id) is None
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()


async def test_purge_only_expired_terminal_jobs() -> None:
    async_sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync_sessions = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    keys = [uuid.uuid4().hex for _ in range(4)]
    try:
        jobs = [
            await enqueue_download(async_sessions, key, 200 + index, 200 + index, _track())
            for index, key in enumerate(keys)
        ]
        old = datetime.now(UTC) - timedelta(days=8)
        async with async_sessions.begin() as session:
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == jobs[0].id)
                .values(status="sent", updated_at=old)
            )
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == jobs[1].id)
                .values(status="failed", updated_at=old)
            )
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == jobs[2].id)
                .values(status="pending", updated_at=old)
            )
            await session.execute(
                update(DownloadJob).where(DownloadJob.id == jobs[3].id).values(status="sent")
            )
        with sync_sessions() as session:
            assert purge_terminal_downloads(session) == 2
        async with async_sessions() as session:
            remaining = set(
                await session.scalars(
                    select(DownloadJob.id).where(DownloadJob.request_key.in_(keys))
                )
            )
            assert remaining == {jobs[2].id, jobs[3].id}
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key.in_(keys)))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()
