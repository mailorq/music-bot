import os
import time
import uuid
from unittest.mock import patch

from loadtest.fixtures.barriers import wait_barrier
from music_bot.jobs import worker
from music_bot.media.upload import MediaUpload
from music_bot.models import Track
from music_bot.runtime.processes import run_python_sync

_send_audio = worker._send_audio


def run_fixture(
    module: str, payload: bytes, timeout: float, arguments: tuple[str, ...] = ()
) -> None:
    if module != "music_bot.media.job":
        raise ValueError("unexpected fixture module")
    delay = os.getenv("LOAD_PREPARE_DELAY_SECONDS", "0")
    control = os.getenv("LOAD_FAULT_CONTROL_DIRECTORY", "")
    run_python_sync("loadtest.fixtures.media_job", payload, timeout, (*arguments, delay, control))


def send_fixture(chat_id: int, track: Track, media: MediaUpload, job_id: uuid.UUID) -> str:
    if track.title in {"fault-after-marker", "fault-db-after-marker"}:
        wait_barrier("database" if track.title == "fault-db-after-marker" else "after", 20)
    time.sleep(min(max(float(os.getenv("LOAD_SEND_DELAY_SECONDS", "0")), 0), 30))
    return _send_audio(chat_id, track, media, job_id)


if __name__ == "__main__":
    worker._send_audio = send_fixture
    with patch.object(worker, "run_python_sync", run_fixture):
        worker.celery_app.worker_main(
            ["worker", "--loglevel=info", "--concurrency=2", "--queues=music-downloads"]
        )
