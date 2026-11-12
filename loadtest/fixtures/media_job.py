import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

from loadtest.fixtures.barriers import wait_barrier
from music_bot.media import job
from music_bot.media.contracts import MediaOptions, PreparedMedia
from music_bot.media.download import MediaDownloader
from music_bot.media.pictures import Pictures
from music_bot.media.processing import MediaProcessor, NoSizeReduction
from music_bot.models import Provider, Track


def prepare_fixture(track: Track, directory: Path, options: MediaOptions) -> PreparedMedia:
    codec, extension = (
        ("aac", "m4a")
        if track.provider in {Provider.SPOTIFY, Provider.ITUNES}
        else ("pcm_s24le", "wav")
        if track.provider is Provider.BANDCAMP
        else ("libopus", "webm")
        if track.provider is Provider.YOUTUBE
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
            *(
                ["-b:a", "192k" if codec == "libopus" else "320k"]
                if codec not in {"pcm_s24le", "flac"}
                else []
            ),
            "-threads",
            "1",
            str(output),
        ],
        check=True,
        timeout=450,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if track.title == "fault-before-marker":
        wait_barrier("before", 30)
    time.sleep(min(max(float(os.getenv("LOAD_PREPARE_DELAY_SECONDS", "0")), 0), 30))
    return MediaProcessor().prepare(output, directory, track, options, Pictures())


def download_fixture(
    self: MediaDownloader, track: Track, directory: Path, options: MediaOptions
) -> PreparedMedia:
    return prepare_fixture(track, directory, options)


def run() -> None:
    with patch.object(MediaDownloader, "download", download_fixture):
        try:
            job.run()
        except NoSizeReduction:
            raise SystemExit(4) from None


if __name__ == "__main__":
    if len(sys.argv) == 4:
        delay, control = sys.argv[2:]
        del sys.argv[2:]
        os.environ["LOAD_PREPARE_DELAY_SECONDS"] = delay
        if control:
            os.environ["LOAD_FAULT_CONTROL_DIRECTORY"] = control
    run()
