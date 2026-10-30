import argparse
import asyncio
import uuid
from time import monotonic

import httpx
from sqlalchemy.engine import make_url

from music_bot.jobs import worker
from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadJob, create_async_sessions, enqueue_download


async def main(count: int) -> None:
    url = make_url(worker.settings.database_sync_url).set(drivername="postgresql+asyncpg")
    sessions, engine = create_async_sessions(url.render_as_string(hide_password=False))
    try:
        for _ in range(count):
            user_id = uuid.uuid4().int % ((1 << 63) - 1) + 1
            track = Track(
                provider=Provider.YOUTUBE,
                provider_id="dQw4w9WgXcQ",
                title="scheduler fixture",
                artist="fixture",
                duration_seconds=30,
                url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            )
            queued = await enqueue_download(sessions, uuid.uuid4().hex, user_id, user_id, track)
            deadline = monotonic() + 90
            while monotonic() < deadline:
                async with sessions() as session:
                    job = await session.get(DownloadJob, queued.id)
                    assert job is not None
                    if job.status in {"sent", "failed"}:
                        break
                await asyncio.sleep(0.5)
            assert job is not None and job.status == "sent" and job.attempts == 1
            assert job.file_id and job.delivery_started_at
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                response = await client.get("http://telegram-stub:8081/stats")
                response.raise_for_status()
                assert response.json()["audio_by_chat"].get(str(user_id)) == 1
            print("automatic scheduler delivery passed", flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, choices=range(1, 9), default=1)
    asyncio.run(main(parser.parse_args().count))
