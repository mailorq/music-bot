import io
import sys
from pathlib import Path

import pytest

from music_bot.media import job
from music_bot.media.contracts import MediaRequest
from music_bot.models import CatalogMetadata, Provider, Track


@pytest.mark.parametrize("oversized", [False, True])
def test_media_input_bounds_preserve_large_catalog_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, oversized: bool
) -> None:
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="11dFghVXANMlKmJXsNCbNl",
        title="Song",
        artist="Artist",
        url="https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        duration_seconds=180,
        metadata=CatalogMetadata(
            artists=("\U0001f600" * 250,) * 20, album_artists=("\U0001f600" * 250,) * 20
        ),
    )
    payload = b"x" * 65537 if oversized else MediaRequest(track=track).model_dump_json().encode()
    assert len(payload) > 8192
    captured: list[Track] = []
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    monkeypatch.setattr(sys, "argv", ["job", str(tmp_path)])
    monkeypatch.setattr(
        job.MediaDownloader,
        "download",
        lambda self, received, directory, options: captured.append(received),
    )
    monkeypatch.setattr(job, "write_prepared", lambda *args: None)
    if oversized:
        with pytest.raises(ValueError, match="too large"):
            job.run()
        assert not captured
    else:
        job.run()
        assert captured == [track]
