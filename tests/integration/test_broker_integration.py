import asyncio
import importlib
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from kombu import Connection
from sqlalchemy import delete, update

from music_bot.db import DownloadJob, create_async_sessions, enqueue_download
from music_bot.models import Provider, Track

pytestmark = pytest.mark.integration


async def test_recovery_publishes_old_pending_job_to_rabbitmq() -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    request_key = uuid.uuid4().hex
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )
    try:
        job_id = await enqueue_download(sessions, request_key, 42, 42, track)
        async with sessions.begin() as session:
            await session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job_id)
                .values(created_at=datetime.now(UTC) - timedelta(minutes=1))
            )
        worker = importlib.import_module("music_bot.worker")

        await asyncio.to_thread(worker.recover_downloads)

        def read_message() -> tuple[str, str]:
            with Connection(os.environ["TEST_RABBITMQ_URL"]) as connection:
                channel = connection.channel()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    message = channel.basic_get("celery", no_ack=False)
                    if message is not None:
                        task = message.headers["task"]
                        args = json.loads(message.body)[0]
                        channel.basic_ack(message.delivery_info["delivery_tag"])
                        return task, args[0]
                    time.sleep(0.1)
                raise AssertionError("recovery task was not published")

        task, argument = await asyncio.to_thread(read_message)
        assert task == "music_bot.download"
        assert argument == str(job_id)
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == request_key))
        await engine.dispose()
