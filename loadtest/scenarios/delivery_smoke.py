import asyncio
import time
import uuid

import httpx
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from music_bot.jobs import worker
from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadJob, create_async_sessions, enqueue_download


async def main() -> None:
    url = make_url(worker.settings.database_sync_url).set(drivername="postgresql+asyncpg")
    sessions, engine = create_async_sessions(url.render_as_string(hide_password=False))
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        title="fixture",
        artist="fixture",
        duration_seconds=30,
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        direct=True,
    )
    try:
        with httpx.Client(
            base_url="http://telegram-stub:8081", timeout=5, trust_env=False
        ) as client:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                worker.dispatch_downloads()
                async with sessions() as session:
                    active = await session.scalar(
                        select(func.count())
                        .select_from(DownloadJob)
                        .where(DownloadJob.status.in_(("pending", "processing")))
                    )
                if not active:
                    break
                await asyncio.sleep(0.5)
            else:
                raise AssertionError("existing test jobs did not drain")
            for mode, status, attempts, delivered in (
                ("success", "sent", 1, 1),
                ("retry", "sent", 2, 1),
                ("server_error", "sent", 2, 1),
                ("rejected", "failed", 1, 0),
                ("malformed", "failed", 1, 1),
                ("disconnect", "failed", 1, 1),
            ):
                client.post("/control", json={"mode": mode, "remaining": 1}).raise_for_status()
                user_id = uuid.uuid4().int % ((1 << 63) - 1) + 1
                job = await enqueue_download(sessions, uuid.uuid4().hex, user_id, user_id, track)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    worker.dispatch_downloads()
                    async with sessions() as session:
                        row = await session.scalar(
                            select(DownloadJob).where(DownloadJob.id == job.id)
                        )
                        assert row is not None
                        if row.status in {"sent", "failed"}:
                            break
                    await asyncio.sleep(0.25)
                else:
                    raise AssertionError(f"{mode} delivery did not terminate")
                assert row.status == status and row.attempts == attempts, (
                    mode,
                    row.status,
                    row.attempts,
                )
                if mode in {"malformed", "disconnect"}:
                    assert row.error_code == "delivery_unknown"
                if status == "sent":
                    assert row.file_id and row.delivery_started_at
                worker.celery_app.send_task("music_bot.download", args=[str(job.id)], expires=125)
                await asyncio.sleep(0.5)
                counts = client.get("/stats").json()["audio_by_chat"]
                assert counts.get(str(user_id), 0) == delivered, (mode, counts.get(str(user_id)))
                print(
                    f"{mode}: {status}, attempts={attempts}, accepted_audio={delivered}", flush=True
                )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
