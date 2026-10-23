import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

from music_bot.media.deadline import media_deadline
from music_bot.media.errors import DownloadError

_CONTAINERS = "mp3,mov,mp4,m4a,3gp,3g2,mj2,aac,flac,wav,matroska,webm,ogg"


class AudioProbe(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    codec: str = Field(min_length=1, max_length=40)
    profile: str | None = Field(default=None, max_length=40)
    container: str = Field(min_length=1, max_length=100)
    duration: FiniteFloat = Field(gt=0, le=86400)
    sample_rate: int = Field(ge=8000, le=192000)
    channels: int = Field(ge=1, le=8)
    sample_fmt: str = Field(min_length=1, max_length=16)
    bit_depth: int | None = Field(default=None, ge=1, le=64)


def capture_native(command: list[str], timeout: float = 15, limit: int = 8192) -> bytes:
    try:
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as process:
            try:
                with media_deadline(timeout):
                    if process.stdout is None:
                        raise DownloadError("native output pipe is unavailable")
                    body = process.stdout.read(limit + 1)
                    if len(body) > limit:
                        raise DownloadError("native response is too large")
                    process.wait()
                if process.returncode:
                    raise DownloadError("native audio probe failed")
                return body
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait()
    except OSError as error:
        raise DownloadError("native audio probe failed") from error


def _integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("invalid probe integer")
    return int(value)


def probe_audio(path: Path, ffprobe: str = "ffprobe") -> AudioProbe:
    import orjson

    body = capture_native(
        [
            ffprobe,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            _CONTAINERS,
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,profile,sample_rate,channels,sample_fmt,bits_per_sample,bits_per_raw_sample:format=format_name,duration",
            "-of",
            "json",
            str(path),
        ]
    )
    try:
        data = orjson.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get("format"), dict):
            raise ValueError("invalid audio format")
        streams = data["streams"]
        if not isinstance(streams, list) or len(streams) != 1 or not isinstance(streams[0], dict):
            raise ValueError("audio stream is missing")
        stream, container = streams[0], data["format"]
        depth = (
            _integer(stream.get("bits_per_raw_sample", 0))
            or _integer(stream.get("bits_per_sample", 0))
            or None
        )
        return AudioProbe(
            codec=stream["codec_name"],
            profile=stream.get("profile"),
            container=container["format_name"],
            duration=float(container["duration"]),
            sample_rate=_integer(stream["sample_rate"]),
            channels=_integer(stream["channels"]),
            sample_fmt=stream["sample_fmt"],
            bit_depth=depth,
        )
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise DownloadError("invalid audio probe response") from error


def valid_duration(probe: AudioProbe, *, encoded: bool = False) -> bool:
    margin = 2 * 1152 / probe.sample_rate if encoded and probe.codec == "mp3" else 0
    return 30 <= probe.duration <= 1200 + margin


def verify_decode(path: Path, ffmpeg: str = "ffmpeg") -> None:
    command = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-xerror",
        "-err_detect",
        "explode",
        "-threads",
        "1",
        "-protocol_whitelist",
        "file,pipe",
        "-format_whitelist",
        _CONTAINERS,
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-vn",
        "-threads",
        "1",
        "-f",
        "null",
        "-",
    ]
    try:
        subprocess.run(
            command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DownloadError("audio integrity verification failed") from error
