import asyncio
import os
import uuid

import pytest
from sqlalchemy import delete, select

from music_bot.db import (
    DownloadJob,
    claim_download,
    create_async_sessions,
    create_sync_sessions,
    enqueue_download,
    finish_download,
)
from music_bot.models import Provider, Track

pytestmark = pytest.mark.integration


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )


async def test_concurrent_enqueue_and_claim_preserve_single_job() -> None:
    async_url = os.environ["TEST_DATABASE_URL"]
    sync_url = os.environ["TEST_DATABASE_SYNC_URL"]
    async_sessions, engine = create_async_sessions(async_url)
    sync_sessions = create_sync_sessions(sync_url)
    request_key = uuid.uuid4().hex
    try:
        ids = await asyncio.gather(
            *(enqueue_download(async_sessions, request_key, 42, 42, _track()) for _ in range(2))
        )
        assert ids[0] == ids[1]

        def claim() -> DownloadJob | None:
            with sync_sessions() as session:
                return claim_download(session, ids[0])

        claimed = await asyncio.gather(asyncio.to_thread(claim), asyncio.to_thread(claim))
        winners = [job for job in claimed if job is not None]
        assert len(winners) == 1
        attempt = winners[0].attempts

        with sync_sessions() as session, pytest.raises(RuntimeError, match="claim expired"):
            finish_download(session, ids[0], attempt - 1, "stale-file")
        with sync_sessions() as session:
            finish_download(session, ids[0], attempt, "file-id")
        async with async_sessions() as session:
            job = await session.scalar(select(DownloadJob).where(DownloadJob.id == ids[0]))
            assert job is not None
            assert job.status == "sent"
            assert job.file_id == "file-id"
    finally:
        async with async_sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == request_key))
        await engine.dispose()
        sync_sessions.kw["bind"].dispose()
