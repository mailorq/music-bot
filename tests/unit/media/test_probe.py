import json
from pathlib import Path

import pytest

from music_bot.media import probe
from music_bot.media.errors import DownloadError


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        [],
        {"streams": [None], "format": {}},
        {"streams": [42], "format": {}},
        {"streams": [], "format": {}},
        {"streams": [{}], "format": None},
    ],
)
def test_malformed_probe_has_controlled_error(
    monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    monkeypatch.setattr(probe, "capture_native", lambda *_: json.dumps(value).encode())
    with pytest.raises(DownloadError, match="probe response"):
        probe.probe_audio(Path("source"))
