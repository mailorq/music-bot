import os
import uuid

import pytest
from sqlalchemy import delete, text
from sqlalchemy.exc import ProgrammingError

from music_bot.models import Provider, Track
from music_bot.storage.postgres import (
    DownloadJob,
    claim_download,
    create_async_sessions,
    create_sync_sessions,
    enqueue_download,
    finish_download,
    mark_delivery_started,
)

pytestmark = pytest.mark.integration


async def test_runtime_role_can_process_jobs_without_schema_or_cluster_privileges() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    runtime = create_sync_sessions(os.environ["TEST_DATABASE_RUNTIME_URL"])
    key = uuid.uuid4().hex
    try:
        track = Track(
            provider=Provider.YOUTUBE,
            provider_id="dQw4w9WgXcQ",
            title="sample",
            artist="sample",
            duration_seconds=30,
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        job = await enqueue_download(sessions, key, 864, 864, track)
        with runtime() as session:
            privileges = session.execute(
                text(
                    "select rolsuper, rolcreatedb, rolcreaterole from pg_roles "
                    "where rolname = current_user"
                )
            ).one()
            assert privileges == (False, False, False)
        with runtime() as session, pytest.raises(ProgrammingError):
            session.execute(text("create table public.forbidden_runtime_table (id int)"))
        with runtime() as session, pytest.raises(ProgrammingError):
            session.execute(text("update alembic_version set version_num = version_num"))
        with runtime() as session:
            claimed = claim_download(session, job.id)
        assert claimed is not None
        with runtime() as session:
            mark_delivery_started(session, job.id, claimed.attempts)
        with runtime() as session:
            finish_download(session, job.id, claimed.attempts, "file-id")
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == key))
        await engine.dispose()
        runtime.kw["bind"].dispose()
