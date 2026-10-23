import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from music_bot.media.errors import DownloadError
from music_bot.models import Track

MAX_SOURCE_BYTES = 100 * 1024 * 1024
MAX_OUTPUT_BYTES = 50_000_000
MANIFEST_BYTES = 8192
MP3_SAMPLE_RATES = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000})


class OutputMode(StrEnum):
    LEGACY_MP3 = "legacy_mp3"
    AUTO = "auto"
    COMPACT = "compact"


class AudioFormat(StrEnum):
    MP3 = "mp3"
    M4A = "m4a"
    FLAC = "flac"


class MediaOptions(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    mode: OutputMode = OutputMode.LEGACY_MP3
    policy_version: int = Field(default=0, ge=0, le=1)
    flac_enabled: bool = False
    compact_reference_bytes: int | None = Field(default=None, ge=1, le=MAX_OUTPUT_BYTES)

    @model_validator(mode="after")
    def validate_policy(self) -> MediaOptions:
        if self.policy_version != (0 if self.mode is OutputMode.LEGACY_MP3 else 1):
            raise ValueError("unsupported media policy")
        if self.mode is not OutputMode.AUTO and self.flac_enabled:
            raise ValueError("flac requires auto mode")
        if (self.mode is OutputMode.COMPACT) != (self.compact_reference_bytes is not None):
            raise ValueError("compact requires a reference size")
        return self


LEGACY_OPTIONS = MediaOptions()


class MediaRequest(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    track: Track
    options: MediaOptions = MediaOptions()


def useful_reduction(smaller_bytes: int, original_bytes: int) -> bool:
    return smaller_bytes <= original_bytes * 0.8 and original_bytes - smaller_bytes >= 256 * 1024


class PreparedMedia(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")

    version: int = Field(default=1, ge=1, le=1)
    format: AudioFormat
    codec: Literal["mp3", "aac", "flac"]
    duration_seconds: FiniteFloat = Field(ge=30, le=1200.3)
    sample_rate: int = Field(ge=8000, le=192000)
    channels: int = Field(ge=1, le=8)
    bit_depth: int | None = Field(default=None, ge=16, le=32)
    size_bytes: int = Field(ge=1, le=MAX_OUTPUT_BYTES)
    processing: Literal["copy", "lossless", "transcoded"]
    reason: Literal["preserved", "compatibility", "size", "compact", "legacy"]
    mode: OutputMode
    artwork_bytes: int = Field(default=0, ge=0, le=2 * 1024 * 1024)
    thumbnail_bytes: int = Field(default=0, ge=0, lt=200000)

    @model_validator(mode="after")
    def validate_format(self) -> PreparedMedia:
        if self.bit_depth not in {None, 16, 24, 32}:
            raise ValueError("unsupported output bit depth")
        margin = 0.0
        if self.format is AudioFormat.MP3:
            if self.sample_rate not in MP3_SAMPLE_RATES:
                raise ValueError("unsupported mp3 sample rate")
            margin = 2 * 1152 / self.sample_rate
        elif self.format is AudioFormat.M4A:
            if self.sample_rate > 96000:
                raise ValueError("unsupported aac sample rate")
            margin = 2 * 1024 / self.sample_rate
        if self.duration_seconds > 1200 + margin:
            raise ValueError("output duration exceeds limit")
        if (
            self.codec
            != {AudioFormat.MP3: "mp3", AudioFormat.M4A: "aac", AudioFormat.FLAC: "flac"}[
                self.format
            ]
        ):
            raise ValueError("output codec and container disagree")
        if self.format is not AudioFormat.FLAC and (
            self.bit_depth is not None or self.channels > 2
        ):
            raise ValueError("invalid compatible audio profile")
        if self.format is AudioFormat.FLAC and self.bit_depth is None:
            raise ValueError("lossless output requires a measured bit depth")
        if self.processing == "lossless" and self.format is not AudioFormat.FLAC:
            raise ValueError("invalid lossless conversion")
        if self.processing == "transcoded" and self.format is not AudioFormat.MP3:
            raise ValueError("invalid lossy conversion")
        if self.mode is not OutputMode.AUTO and self.format is not AudioFormat.MP3:
            raise ValueError("profile requires mp3")
        return self

    @property
    def filename(self) -> str:
        return f"track.{self.format.value}"

    @property
    def mime_type(self) -> str:
        return {
            AudioFormat.MP3: "audio/mpeg",
            AudioFormat.M4A: "audio/mp4",
            AudioFormat.FLAC: "audio/flac",
        }[self.format]

    @property
    def smaller_available(self) -> bool:
        estimate = int(self.duration_seconds * 16000) + self.artwork_bytes + 65536
        return self.mode is OutputMode.AUTO and useful_reduction(estimate, self.size_bytes)


@contextmanager
def open_regular(path: Path, expected_size: int | None = None) -> Iterator[BinaryIO]:
    if path.is_symlink():
        raise DownloadError("media artifact is a symbolic link")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            expected_size is not None and info.st_size != expected_size
        ):
            raise DownloadError("invalid media artifact")
        yield source


def read_prepared(directory: Path) -> PreparedMedia:
    with open_regular(directory / "prepared.json") as source:
        body = source.read(MANIFEST_BYTES + 1)
    if len(body) > MANIFEST_BYTES:
        raise DownloadError("media manifest is too large")
    prepared = PreparedMedia.model_validate_json(body)
    with open_regular(directory / prepared.filename, prepared.size_bytes):
        pass
    if prepared.thumbnail_bytes:
        with open_regular(directory / "thumbnail.jpg", prepared.thumbnail_bytes):
            pass
    return prepared


def write_prepared(directory: Path, prepared: PreparedMedia) -> None:
    destination = directory / "prepared.tmp"
    with destination.open("wb") as output:
        output.write(prepared.model_dump_json().encode())
    destination.replace(directory / "prepared.json")
