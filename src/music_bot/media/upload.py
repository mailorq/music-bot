import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from music_bot.media.contracts import MAX_OUTPUT_BYTES, PreparedMedia, open_regular
from music_bot.media.errors import DownloadError


@dataclass(frozen=True, slots=True)
class MediaUpload:
    prepared: PreparedMedia
    audio: BinaryIO
    thumbnail: BinaryIO | None

    def verify_size(self) -> None:
        size = os.fstat(self.audio.fileno()).st_size
        if size != self.prepared.size_bytes or not 0 < size <= MAX_OUTPUT_BYTES:
            raise DownloadError("upload size changed")
        if (
            self.thumbnail is not None
            and os.fstat(self.thumbnail.fileno()).st_size != self.prepared.thumbnail_bytes
        ):
            raise DownloadError("thumbnail size changed")


@contextmanager
def open_upload(directory: Path, prepared: PreparedMedia) -> Iterator[MediaUpload]:
    with ExitStack() as stack:
        audio = stack.enter_context(
            open_regular(directory / prepared.filename, prepared.size_bytes)
        )
        thumbnail = (
            stack.enter_context(open_regular(directory / "thumbnail.jpg", prepared.thumbnail_bytes))
            if prepared.thumbnail_bytes
            else None
        )
        yield MediaUpload(prepared, audio, thumbnail)
