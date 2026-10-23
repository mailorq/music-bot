import importlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import OperationalError

from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadJob,
    claim_download,
    create_async_sessions,
    create_sync_sessions,
    enqueue_download,
    fail_download,
    finish_download,
    get_download_status,
    mark_delivery_started,
)
from tests.media_fixtures import prepare_fixture

pytestmark = pytest.mark.integration


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        duration_seconds=30,
        title="sample",
        artist="sample",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )


@pytest.mark.parametrize("attempts", [1, 3])
async def test_expired_started_delivery_is_not_sent_again(attempts: int) -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    try:
        job = await enqueue_download(sessions, key, 861, 861, _track())
        with sync() as session:
            claimed = claim_download(session, job.id)
        assert claimed is not None
        with sync() as session:
            mark_delivery_started(session, job.id, claimed.attempts)
        async with sessions.begin() as session:
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job.id)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=1), attempts=attempts)
            )
        with sync() as session:
            recovered = claim_download(session, job.id)
        assert recovered is not None and recovered.status == "failed"
        assert recovered.error_code == "delivery_unknown"
        assert await get_download_status(sessions, key) == "delivery_unknown"
        assert recovered.attempts == attempts
        with sync() as session:
            assert claim_download(session, job.id) is None
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync.kw["bind"].dispose()


async def test_definitive_retry_clears_marker_and_finish_is_idempotent() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    try:
        job = await enqueue_download(sessions, key, 862, 862, _track())
        with sync() as session:
            first = claim_download(session, job.id)
        assert first is not None
        with sync() as session:
            mark_delivery_started(session, job.id, first.attempts)
        with sync() as session:
            assert fail_download(session, job.id, first.attempts, "telegram_transient", 0)
        with sync() as session:
            second = claim_download(session, job.id)
        assert second is not None and second.delivery_started_at is None
        with sync() as session, pytest.raises(RuntimeError, match="expired"):
            mark_delivery_started(session, job.id, first.attempts)
        with sync() as session:
            mark_delivery_started(session, job.id, second.attempts)
        for _ in range(2):
            with sync() as session:
                finish_download(session, job.id, second.attempts, "file-id")
        with sync() as session, pytest.raises(RuntimeError, match="expired"):
            finish_download(session, job.id, first.attempts, "other-file")
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync.kw["bind"].dispose()


async def test_failed_post_send_commit_is_recovered_without_another_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    sync = create_sync_sessions(os.environ["TEST_DATABASE_SYNC_URL"])
    key = uuid.uuid4().hex
    worker = importlib.import_module("music_bot.jobs.worker")
    send = MagicMock(return_value="file-id")
    notify = MagicMock()
    monkeypatch.setattr(worker, "sessions", sync)
    monkeypatch.setattr(worker, "_prepare_media", prepare_fixture)
    monkeypatch.setattr(worker, "_send_audio", send)
    monkeypatch.setattr(worker, "_notify_failure", notify)
    monkeypatch.setattr(
        worker, "finish_download", MagicMock(side_effect=OperationalError("commit", {}, None))
    )
    try:
        job = await enqueue_download(sessions, key, 863, 863, _track())
        worker.run_download(str(job.id))
        async with sessions.begin() as session:
            row = await session.scalar(select(DownloadJob).where(DownloadJob.id == job.id))
            assert row is not None and row.delivery_started_at is not None
            assert row.status == "processing"
            row.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        worker.run_download(str(job.id))
        send.assert_called_once()
        notify.assert_not_called()
        async with sessions() as session:
            row = await session.scalar(select(DownloadJob).where(DownloadJob.id == job.id))
            assert row is not None and row.error_code == "delivery_unknown"
            assert row.status == "failed"
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        sync.kw["bind"].dispose()
