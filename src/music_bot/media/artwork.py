import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from music_bot.media.deadline import media_deadline
from music_bot.media.errors import DownloadError
from music_bot.models import ARTWORK_HOSTS

_MAX_BYTES = 2 * 1024 * 1024
_MAX_PIXELS = 2048 * 2048
_FORMATS = {
    ".jpg": ("image/jpeg", b"\xff\xd8\xff", "jpeg_pipe", "mjpeg"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n", "png_pipe", "png"),
    ".webp": ("image/webp", b"RIFF", "webp_pipe", "webp"),
}


def image_input_arguments(path: Path) -> list[str]:
    _, _, demuxer, codec = _FORMATS[path.suffix]
    return [
        "-max_alloc",
        str(64 * 1024 * 1024),
        "-max_pixels",
        str(_MAX_PIXELS),
        "-threads",
        "1",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        demuxer,
        "-codec_whitelist",
        codec,
        "-f",
        demuxer,
        "-i",
        str(path),
    ]


def fetch_artwork(url: str | None, directory: Path, ffprobe_path: str) -> Path | None:
    if url is None:
        return None
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ARTWORK_HOSTS
            or parsed.port is not None
            or parsed.username is not None
            or parsed.password is not None
        ):
            return None
        with media_deadline():
            with httpx.Client(timeout=3, follow_redirects=False, trust_env=False) as client:
                with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                    response.raise_for_status()
                    if (
                        response.headers.get("content-encoding", "identity").strip().casefold()
                        != "identity"
                    ):
                        return None
                    content_type = (
                        response.headers.get("content-type", "").split(";")[0].strip().casefold()
                    )
                    suffix = next(
                        (suffix for suffix, spec in _FORMATS.items() if spec[0] == content_type),
                        None,
                    )
                    if suffix is None:
                        return None
                    destination = directory / f"artwork{suffix}"
                    size = 0
                    with destination.open("wb") as output:
                        for chunk in response.iter_raw(chunk_size=4096):
                            size += len(chunk)
                            if size > _MAX_BYTES:
                                return None
                            output.write(chunk)
            with destination.open("rb") as source:
                header = source.read(12)
            if not header.startswith(_FORMATS[suffix][1]) or (
                suffix == ".webp" and header[8:12] != b"WEBP"
            ):
                return None
            probe = subprocess.run(
                [
                    ffprobe_path,
                    "-v",
                    "error",
                    *image_input_arguments(destination),
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,width,height",
                    "-of",
                    "csv=p=0",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            codec, raw_width, raw_height = probe.stdout.strip().split(",")
            width, height = int(raw_width), int(raw_height)
            if codec != _FORMATS[suffix][3] or not (0 < width <= 2048 and 0 < height <= 2048):
                return None
            return destination
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        DownloadError,
    ):
        return None
