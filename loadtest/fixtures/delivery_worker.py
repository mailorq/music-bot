import os
import subprocess
import time
from pathlib import Path

from music_bot.jobs import worker
from music_bot.models import Track


def prepare_fixture(track: Track, directory: Path) -> Path:
    output = directory / "track.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={track.duration_seconds}",
            "-codec:a",
            "libmp3lame",
            "-b:a",
            "192k",
            "-threads",
            "1",
            str(output),
        ],
        check=True,
        timeout=450,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(min(max(float(os.getenv("LOAD_PREPARE_DELAY_SECONDS", "0")), 0), 30))
    return output


_send_audio = worker._send_audio


def send_fixture(chat_id: int, track: Track, path: Path) -> str:
    time.sleep(min(max(float(os.getenv("LOAD_SEND_DELAY_SECONDS", "0")), 0), 30))
    return _send_audio(chat_id, track, path)


if __name__ == "__main__":
    worker._prepare_mp3 = prepare_fixture
    worker._send_audio = send_fixture
    worker.celery_app.worker_main(
        ["worker", "--loglevel=info", "--concurrency=2", "--queues=music-downloads"]
    )
