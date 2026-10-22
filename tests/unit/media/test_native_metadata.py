import json
import shutil
import subprocess
from pathlib import Path

import pytest

from music_bot.media.download import Mp3Downloader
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
    Mp3Downloader()._convert(source, output, track, None)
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
