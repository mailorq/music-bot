import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from music_bot.media import download
from music_bot.models import Provider, Track


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="native codecs are unavailable",
)
@pytest.mark.parametrize("sample_rate", [8000, 44100, 48000])
def test_twenty_minute_audio_survives_mp3_frame_padding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sample_rate: int
) -> None:
    source = tmp_path / "source.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate={sample_rate}:duration=1200",
            "-c:a",
            "flac",
            str(source),
        ],
        check=True,
        timeout=120,
    )

    class LocalSource:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> LocalSource:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            return {"duration": 1200, "webpage_url": url}

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(source)

    monkeypatch.setattr(download, "YoutubeDL", LocalSource)
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="tone",
        artist="fixture",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=1200,
        direct=True,
    )
    output = download.MediaDownloader().download(track, tmp_path)
    assert output.filename == "track.mp3"
    assert 0 < (tmp_path / output.filename).stat().st_size < 50 * 1024 * 1024


@pytest.mark.parametrize("duration, rate", [(1201.0, 8000), (1200.06, 48000), (1200.0, 0)])
def test_output_margin_does_not_accept_extra_audio_or_invalid_sample_rate(
    duration: float, rate: int
) -> None:
    assert not download.valid_mp3_duration(duration, rate)
