import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from music_bot.media import download, matching
from music_bot.media.contracts import AudioFormat
from music_bot.media.download import MediaDownloader
from music_bot.media.probe import probe_audio
from music_bot.media.processing import MediaProcessor, ProcessingPlan
from music_bot.models import CatalogMetadata, Provider, Track


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="native codecs are unavailable",
)
@pytest.mark.parametrize("released", ["2020", "2020-02", "2020-02-29"])
def test_native_mp3_preserves_catalog_tags_and_discards_source_tags(
    tmp_path: Path, released: str
) -> None:
    source = tmp_path / "source.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-metadata",
            "album=Wrong album",
            "-metadata",
            "comment=Foreign comment",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=15,
    )
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="11dFghVXANMlKmJXsNCbNl",
        title="Catalog song",
        artist="Artist",
        url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        duration_seconds=180,
        isrc="USABC2000001",
        metadata=CatalogMetadata(
            artists=("Artist", "Guest"),
            album="Catalog album",
            album_artists=("Various Artists",),
            release_date=released,
            track_number=2,
            track_count=12,
            explicit=True,
        ),
    )
    output = tmp_path / "track.mp3"
    MediaProcessor().convert(
        source,
        output,
        track,
        probe_audio(source),
        ProcessingPlan(AudioFormat.MP3, "transcoded", "legacy", 192),
        None,
    )
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(output)],
        check=True,
        capture_output=True,
        timeout=15,
    )
    tags = {
        key.casefold(): value for key, value in json.loads(result.stdout)["format"]["tags"].items()
    }
    assert tags["title"] == track.title and tags["artist"] == "Artist; Guest"
    assert tags["album"] == "Catalog album" and tags["album_artist"] == "Various Artists"
    assert tags["release_date"] == released and tags["track"] == "2/12"
    assert tags["isrc"] == track.isrc and tags["explicit"] == "1"
    assert tags["source_url"] == track.url and "comment" not in tags


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or sys.platform == "win32",
    reason="native posix runtime is required",
)
def test_catalog_selection_to_native_mp3_keeps_original_album(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    source = tmp_path / "source.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=30",
            "-metadata",
            "album=Audio source album",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
        timeout=15,
    )
    video_url = "https://music.youtube.com/watch?v=abcdefghijk"
    candidate = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url=video_url,
        duration_seconds=30,
    )
    monkeypatch.setattr(
        matching,
        "YoutubeMusicProvider",
        lambda: SimpleNamespace(search=lambda *_: [candidate], close=lambda: None),
    )

    class Extractor:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> Extractor:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert url == video_url
            return {
                "id": "abcdefghijk",
                "title": "Song",
                "artists": ["Artist"],
                "webpage_url": url,
                "duration": 30,
                "album": "Audio source album",
            }

        def prepare_filename(self, info: Any) -> str:
            return str(source)

    monkeypatch.setattr(matching, "YoutubeDL", Extractor)
    monkeypatch.setattr(download, "YoutubeDL", Extractor)
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="11dFghVXANMlKmJXsNCbNl",
        title="Song",
        artist="Artist",
        url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        duration_seconds=30,
        metadata=CatalogMetadata(artists=("Artist",), album="Catalog album"),
    )
    prepared = MediaDownloader().download(track, tmp_path)
    output = tmp_path / prepared.filename
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(output)],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    tags = json.loads(probe.stdout)["format"]["tags"]
    assert tags["album"] == "Catalog album" and tags["source_url"] == track.url
