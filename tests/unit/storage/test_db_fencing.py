import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS
from music_bot.storage import sync_database as db
from music_bot.storage.postgres import DownloadJob, claim_download, fail_download, finish_download


def _claimed_job() -> DownloadJob:
    now = datetime.now(UTC)
    return DownloadJob(
        id=uuid.uuid4(),
        request_key="key",
        user_id=1,
        chat_id=1,
        track_data={},
        status="processing",
        attempts=2,
        available_at=now,
        next_dispatch_at=now,
        created_at=now,
        updated_at=now,
    )


def test_stale_worker_cannot_finish_or_fail_new_attempt() -> None:
    job = _claimed_job()
    session = MagicMock()
    session.get.return_value = job

    with pytest.raises(RuntimeError, match="claim expired"):
        finish_download(session, job.id, 1, "file-id")
    fail_download(session, job.id, 1, "old_error")

    assert job.status == "processing"
    assert job.file_id is None
    assert job.error_code is None


def test_claim_lease_outlives_worker_time_limit() -> None:
    job = _claimed_job()
    job.status = "pending"
    job.attempts = 0
    session = MagicMock()
    session.get.return_value = job

    claim_download(session, job.id)

    assert job.lease_until is not None
    assert (job.lease_until - datetime.now(UTC)).total_seconds() > DOWNLOAD_TASK_TIME_LIMIT_SECONDS


def test_exhausted_claim_returns_terminal_job_once() -> None:
    job = _claimed_job()
    job.attempts = 3
    job.lease_until = datetime.now(UTC)
    session = MagicMock()
    session.get.return_value = job

    exhausted = claim_download(session, job.id)

    assert exhausted is job
    assert job.status == "failed"
    assert job.error_code == "attempt_limit"
    assert job.lease_until is None
    assert claim_download(session, job.id) is None


def test_sync_database_calls_have_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    create_engine = MagicMock(return_value=engine)
    sessionmaker = MagicMock()
    monkeypatch.setattr(db, "create_engine", create_engine)
    monkeypatch.setattr(db, "sessionmaker", sessionmaker)
    listen = MagicMock()
    monkeypatch.setattr(db.event, "listen", listen)

    db.create_sync_sessions("postgresql+psycopg://test")

    assert create_engine.call_args.kwargs["pool_timeout"] == 1
    assert create_engine.call_args.kwargs["connect_args"] == {
        "connect_timeout": 3,
        "options": "-c statement_timeout=3000",
    }
    sessionmaker.assert_called_once_with(engine, expire_on_commit=False)
    listen.assert_called_once_with(engine, "do_connect", db._connect)
