import subprocess
from dataclasses import dataclass
from pathlib import Path

from music_bot.media.artwork import fetch_artwork, image_input_arguments


@dataclass(frozen=True, slots=True)
class Pictures:
    embedded: Path | None = None
    thumbnail: Path | None = None


def prepare_pictures(url: str | None, directory: Path, ffmpeg: str, ffprobe: str) -> Pictures:
    source = fetch_artwork(url, directory, ffprobe)
    if source is None:
        return Pictures()
    embedded, thumbnail = directory / "picture.jpg", directory / "thumbnail.jpg"
    base = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-y",
        *image_input_arguments(source),
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-c:v",
        "mjpeg",
        "-threads",
        "1",
        "-filter_threads",
        "1",
    ]
    try:
        subprocess.run(
            [*base, "-q:v", "3", "-f", "image2", str(embedded)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if not 0 < embedded.stat().st_size <= 2 * 1024 * 1024:
            return Pictures()
        subprocess.run(
            [
                *base,
                "-vf",
                "scale=w='min(320,iw)':h='min(320,ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "5",
                "-f",
                "image2",
                str(thumbnail),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if not 0 < thumbnail.stat().st_size < 200000:
            return Pictures(embedded)
        return Pictures(embedded, thumbnail)
    except OSError, subprocess.SubprocessError:
        return Pictures()
