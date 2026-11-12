import asyncio
import hashlib
import time
import uuid

import httpx
import orjson
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from music_bot.jobs import worker
from music_bot.media.contracts import MediaOptions, OutputMode, PreparedMedia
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
        async with httpx.AsyncClient(
            base_url="http://telegram-stub:8081", timeout=5, trust_env=False
        ) as client:
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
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
                ("server_error", "failed", 1, 1),
                ("rejected", "failed", 1, 0),
                ("malformed", "failed", 1, 1),
                ("disconnect", "failed", 1, 1),
            ):
                response = await client.post("/control", json={"mode": mode, "remaining": 1})
                response.raise_for_status()
                user_id = uuid.uuid4().int % ((1 << 63) - 1) + 1
                job = await enqueue_download(sessions, uuid.uuid4().hex, user_id, user_id, track)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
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
                if mode in {"server_error", "malformed", "disconnect"}:
                    assert row.error_code == "delivery_unknown"
                if status == "sent":
                    assert row.file_id and row.delivery_started_at
                await asyncio.to_thread(
                    worker.celery_app.send_task,
                    "music_bot.download",
                    args=[str(job.id)],
                    expires=125,
                    retry=False,
                    timeout=3,
                    confirm_timeout=3,
                )
                await asyncio.sleep(0.5)
                counts = (await client.get("/stats")).raise_for_status().json()["audio_by_chat"]
                assert counts.get(str(user_id), 0) == delivered, (mode, counts.get(str(user_id)))
                print(
                    f"{mode}: {status}, attempts={attempts}, accepted_audio={delivered}", flush=True
                )
            for provider, format in [
                (Provider.YOUTUBE, "mp3"),
                (Provider.SPOTIFY, "m4a"),
                (Provider.BANDCAMP, "flac"),
            ]:
                user_id = uuid.uuid4().int % ((1 << 63) - 1) + 1
                identifier, source_url = {
                    Provider.YOUTUBE: ("dQw4w9WgXcQ", track.url),
                    Provider.SPOTIFY: (
                        "11dFghVXANMlKmJXsNCbNl",
                        "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
                    ),
                    Provider.BANDCAMP: ("fixture/song", "https://fixture.bandcamp.com/track/song"),
                }[provider]
                catalog_track = Track(
                    provider=provider,
                    provider_id=identifier,
                    title=track.title,
                    artist=track.artist,
                    url=source_url,
                    duration_seconds=30,
                    direct=True,
                )
                job = await enqueue_download(
                    sessions,
                    uuid.uuid4().hex,
                    user_id,
                    user_id,
                    catalog_track,
                    media_options=MediaOptions(
                        mode=OutputMode.AUTO, policy_version=1, flac_enabled=format == "flac"
                    ),
                )
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    async with sessions() as session:
                        row = await session.get(DownloadJob, job.id)
                        assert row is not None
                        if row.status in {"sent", "failed"}:
                            break
                    await asyncio.sleep(0.25)
                assert row is not None and row.status == "sent" and row.prepared_data is not None, (
                    format,
                    row.error_code if row else "missing job",
                )
                prepared = PreparedMedia.model_validate_json(orjson.dumps(row.prepared_data))
                assert prepared.format.value == format
                print(f"auto {format}: sent with verified media facts", flush=True)
                if not prepared.smaller_available:
                    continue
                response = await client.get(f"/latest/{user_id}/compact")
                data = response.raise_for_status().json()["data"]
                assert data == f"compact:{job.id.hex}"
                key = hashlib.sha256(f"compact:1:{user_id}:{job.id.hex}".encode()).hexdigest()
                payload = {
                    "update_id": int(time.time_ns() % (1 << 31)),
                    "callback_query": {
                        "id": uuid.uuid4().hex,
                        "from": {"id": user_id, "is_bot": False, "first_name": "Fixture"},
                        "chat_instance": "fixture",
                        "data": data,
                        "message": {
                            "message_id": 1,
                            "date": int(time.time()),
                            "chat": {"id": user_id, "type": "private"},
                        },
                    },
                }
                for _ in range(2):
                    response = await client.post(
                        "http://bot:8080/webhook",
                        json=payload,
                        headers={
                            "X-Telegram-Bot-Api-Secret-Token": "loadtest_secret_0123456789abcdef"
                        },
                    )
                    response.raise_for_status()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    async with sessions() as session:
                        compact = await session.scalar(
                            select(DownloadJob).where(DownloadJob.request_key == key)
                        )
                        if compact is not None and compact.status in {"sent", "failed"}:
                            break
                    await asyncio.sleep(0.25)
                assert compact is not None and compact.status == "sent" and compact.prepared_data
                assert (
                    compact.prepared_data["mode"] == "compact"
                    and compact.prepared_data["size_bytes"] <= prepared.size_bytes * 0.8
                )
                counts = (await client.get("/stats")).raise_for_status().json()["audio_by_chat"]
                assert counts[str(user_id)] == 2
                print(f"compact {format}: sent once after callback replay", flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
