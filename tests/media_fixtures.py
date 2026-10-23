from pathlib import Path

from music_bot.media.contracts import LEGACY_OPTIONS, AudioFormat, MediaOptions, PreparedMedia
from music_bot.models import Track


def prepared_fixture(path: Path, options: MediaOptions = LEGACY_OPTIONS) -> PreparedMedia:
    return PreparedMedia(
        format=AudioFormat.MP3,
        codec="mp3",
        duration_seconds=30.0,
        sample_rate=44100,
        channels=1,
        size_bytes=path.stat().st_size,
        processing="transcoded",
        reason="legacy",
        mode=options.mode,
    )


def prepare_fixture(track: Track, directory: Path, options: MediaOptions) -> PreparedMedia:
    path = directory / "track.mp3"
    path.write_bytes(b"ID3fixture")
    return prepared_fixture(path, options)
