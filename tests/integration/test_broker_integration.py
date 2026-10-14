import asyncio
import importlib
import json
import os
import time
import uuid

import pytest
from kombu import Connection
from sqlalchemy import delete

from music_bot.db import DownloadJob, create_async_sessions, enqueue_download
from music_bot.models import Provider, Track

pytestmark = pytest.mark.integration


async def test_dispatch_publishes_pending_job_to_rabbitmq(monkeypatch: pytest.MonkeyPatch) -> None:
    sessions, engine = create_async_sessions(os.environ["TEST_DATABASE_URL"])
    request_key = uuid.uuid4().hex
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )
    try:
        job = await enqueue_download(sessions, request_key, 42, 42, track)
        worker = importlib.import_module("music_bot.worker")
        queue_name = f"test-{uuid.uuid4().hex}"
        send_task = worker.celery_app.send_task

        def send_to_test_queue(
            name: str, args: list[str], expires: int, **options: object
        ) -> object:
            assert expires == 125
            return send_task(name, args=args, queue=queue_name, expires=expires, **options)

        monkeypatch.setattr(worker.celery_app, "send_task", send_to_test_queue)

        await asyncio.to_thread(worker.dispatch_downloads)

        def read_message() -> tuple[str, str]:
            with Connection(os.environ["TEST_RABBITMQ_URL"]) as connection:
                channel = connection.channel()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    message = channel.basic_get(queue_name, no_ack=False)
                    if message is not None:
                        task = message.headers["task"]
                        args = json.loads(message.body)[0]
                        channel.basic_ack(message.delivery_info["delivery_tag"])
                        channel.queue_delete(queue_name)
                        return task, args[0]
                    time.sleep(0.1)
                raise AssertionError("recovery task was not published")

        task, argument = await asyncio.to_thread(read_message)
        assert task == "music_bot.download"
        assert argument == str(job.id)
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DownloadJob).where(DownloadJob.request_key == request_key))
        await engine.dispose()
