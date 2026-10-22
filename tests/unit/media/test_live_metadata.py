import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from loadtest import live_sources
from music_bot.models import CatalogMetadata, Provider, Track


@pytest.mark.parametrize("wrong_album", [False, True])
def test_live_audio_checks_catalog_credits_and_album(
    monkeypatch: pytest.MonkeyPatch, wrong_album: bool
) -> None:
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="11dFghVXANMlKmJXsNCbNl",
        title="Song",
        artist="Artist, Guest",
        url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        duration_seconds=180,
        metadata=CatalogMetadata(artists=("Artist", "Guest"), album="Catalog album"),
    )

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if command[0] != "ffprobe":
            (Path(command[-1]) / "track.mp3").write_bytes(b"audio")
            return subprocess.CompletedProcess(command, 0)
        payload = {
            "streams": [{"codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100"}],
            "format": {
                "duration": "180",
                "tags": {
                    "title": "Song",
                    "artist": "Artist; Guest",
                    "album": "Foreign album" if wrong_album else "Catalog album",
                    "source_url": track.url,
                },
            },
        }
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload).encode())

    monkeypatch.setattr(live_sources.shutil, "which", lambda _: "installed")
    monkeypatch.setattr(live_sources.subprocess, "run", run)
    result = live_sources.check_audio(track)
    assert result["artist_tag"] and result["catalog_tags"] is not wrong_album
    assert result["status"] == ("failed" if wrong_album else "passed")
    assert result["temporary_directory_removed"]
