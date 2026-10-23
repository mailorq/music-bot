import os
import subprocess
import time
import uuid
from pathlib import Path

from music_bot.jobs import worker
from music_bot.media.contracts import MediaOptions, PreparedMedia
from music_bot.media.pictures import Pictures
from music_bot.media.processing import MediaProcessor
from music_bot.media.upload import MediaUpload
from music_bot.models import Provider, Track


def prepare_fixture(track: Track, directory: Path, options: MediaOptions) -> PreparedMedia:
    codec, extension = (
        ("aac", "m4a")
        if track.provider in {Provider.SPOTIFY, Provider.ITUNES}
        else ("flac", "flac")
        if track.provider is Provider.BANDCAMP
        else ("libmp3lame", "mp3")
    )
    output = directory / f"source.{extension}"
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
            codec,
            *(["-b:a", "320k"] if codec != "flac" else []),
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
    return MediaProcessor().prepare(output, directory, track, options, Pictures())


_send_audio = worker._send_audio


def send_fixture(chat_id: int, track: Track, media: MediaUpload, job_id: uuid.UUID) -> str:
    time.sleep(min(max(float(os.getenv("LOAD_SEND_DELAY_SECONDS", "0")), 0), 30))
    return _send_audio(chat_id, track, media, job_id)


if __name__ == "__main__":
    worker._prepare_media = prepare_fixture
    worker._send_audio = send_fixture
    worker.celery_app.worker_main(
        ["worker", "--loglevel=info", "--concurrency=2", "--queues=music-downloads"]
    )
