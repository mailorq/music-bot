import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from loadtest import live_sources
from music_bot.media.contracts import (
    AudioFormat,
    MediaRequest,
    OutputMode,
    PreparedMedia,
    write_prepared,
)
from music_bot.models import CatalogMetadata, Provider, Track


@pytest.mark.parametrize("wrong_album", [False, True])
@pytest.mark.parametrize("format", list(AudioFormat))
@pytest.mark.parametrize(
    "fault", [None, "channels", "sample_rate", "duration", "depth", "truncated"]
)
def test_live_audio_checks_catalog_credits_and_album(
    monkeypatch: pytest.MonkeyPatch, wrong_album: bool, format: AudioFormat, fault: str | None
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

    codec = {AudioFormat.MP3: "mp3", AudioFormat.M4A: "aac", AudioFormat.FLAC: "flac"}[format]

    def prepare(module: str, payload: bytes, timeout: float, arguments: tuple[str, ...]) -> None:
        assert module == "music_bot.media.job" and timeout == 450
        assert MediaRequest.model_validate_json(payload).options.mode is OutputMode.AUTO
        directory = Path(arguments[0])
        (directory / f"track.{format.value}").write_bytes(b"audio")
        write_prepared(
            directory,
            PreparedMedia(
                format=format,
                codec=codec,
                duration_seconds=30.0 if fault in {"duration", "truncated"} else 180.0,
                sample_rate=44100,
                channels=2,
                bit_depth=24 if format is AudioFormat.FLAC else None,
                size_bytes=5,
                processing="copy",
                reason="preserved",
                mode=OutputMode.AUTO,
            ),
        )

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert command[-1].endswith(f"track.{format.value}")
        payload = {
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": codec,
                    "sample_rate": "48000" if fault == "sample_rate" else "44100",
                    "channels": 1 if fault == "channels" else 2,
                    "bits_per_raw_sample": ("16" if fault == "depth" else "24")
                    if format is AudioFormat.FLAC
                    else "0",
                }
            ],
            "format": {
                "duration": "29.9"
                if fault == "duration"
                else "30"
                if fault == "truncated"
                else "180",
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
    monkeypatch.setattr(live_sources, "run_python_sync", prepare)
    monkeypatch.setattr(live_sources.subprocess, "run", run)
    result = live_sources.check_audio(
        track,
        live_sources.MediaOptions(
            mode=OutputMode.AUTO,
            policy_version=1,
            flac_enabled=True,
        ),
    )
    invalid_probe = fault is not None and (fault != "depth" or format is AudioFormat.FLAC)
    if not invalid_probe:
        assert result["artist_tag"] and result["catalog_tags"] is not wrong_album
    assert result["status"] == ("failed" if wrong_album or invalid_probe else "passed")
    assert result["temporary_directory_removed"]
