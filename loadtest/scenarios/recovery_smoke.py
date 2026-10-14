import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.engine import make_url

from music_bot.jobs import worker
from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadJob, create_async_sessions, enqueue_download


async def create() -> None:
    url = make_url(worker.settings.database_sync_url).set(drivername="postgresql+asyncpg")
    sessions, engine = create_async_sessions(url.render_as_string(hide_password=False))
    try:
        user_id = uuid.uuid4().int % ((1 << 63) - 1) + 1
        track = Track(
            provider=Provider.YOUTUBE,
            provider_id="dQw4w9WgXcQ",
            title="fixture",
            artist="fixture",
            duration_seconds=30,
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            direct=True,
        )
        job = await enqueue_download(sessions, uuid.uuid4().hex, user_id, user_id, track)
        print(json.dumps({"job_id": str(job.id), "user_id": user_id}))
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("create", "expire", "dispatch", "status"))
    parser.add_argument("--job", type=uuid.UUID)
    args = parser.parse_args()
    if args.action == "create":
        asyncio.run(create())
        return
    if args.action == "dispatch":
        worker.dispatch_downloads()
        return
    if args.job is None:
        parser.error("job id required")
    with worker.sessions.begin() as session:
        if args.action == "expire":
            past = datetime.now(UTC) - timedelta(seconds=1)
            session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == args.job)
                .values(lease_until=past, next_dispatch_at=past, available_at=past)
            )
        row = session.get(DownloadJob, args.job)
        assert row is not None
        print(
            json.dumps(
                {
                    "status": row.status,
                    "attempts": row.attempts,
                    "started": row.delivery_started_at is not None,
                    "error_code": row.error_code,
                    "file_id": row.file_id,
                }
            )
        )


if __name__ == "__main__":
    main()
