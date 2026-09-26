import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from music_bot.config import DOWNLOAD_TASK_TIME_LIMIT_SECONDS
from music_bot.db import DownloadJob, claim_download, fail_download, finish_download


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
