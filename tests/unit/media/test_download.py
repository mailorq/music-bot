from pathlib import Path
from typing import Any

import pytest

from music_bot.media import download
from music_bot.media.matching import AudioSource
from music_bot.models import Provider, Track
from tests.media_fixtures import prepared_fixture


def _track(provider: Provider = Provider.YOUTUBE_MUSIC) -> Track:
    url = (
        "https://music.youtube.com/watch?v=ZrOKjDZOtkA"
        if provider is Provider.YOUTUBE_MUSIC
        else "https://open.spotify.com/track/sample"
    )
    return Track(
        provider=provider,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url=url,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "ZrOKjDZOtkA"},
        {"title": "Oasis Wonderwall Live"},
        {"duration": 900},
        {"is_live": True},
        {"webpage_url": "https://127.0.0.1/test"},
    ],
)
def test_catalog_download_rechecks_actual_download_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changes: dict[str, Any]
) -> None:
    info = {
        "id": "abcdefghijk",
        "title": "Oasis Wonderwall",
        "duration": 259,
        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
    }
    closed: list[bool] = []

    class Ydl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> Ydl:
            return self

        def __exit__(self, *args: Any) -> None:
            closed.append(True)

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert download and url == info["webpage_url"]
            return {**info, **changes}

        def prepare_filename(self, *args: Any) -> str:
            pytest.fail("changed source must never reach conversion")

    monkeypatch.setattr(
        download, "select_source", lambda _: AudioSource(info["webpage_url"], info["id"], info)
    )
    monkeypatch.setattr(download, "YoutubeDL", Ydl)
    with pytest.raises(download.DownloadError):
        download.MediaDownloader().download(_track(Provider.SPOTIFY), tmp_path)
    assert closed == [True]


def test_downloader_passes_validated_source_to_processor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from music_bot.media.contracts import MediaOptions, OutputMode

    source = tmp_path / "source.webm"

    class Extractor:
        def __init__(self, options: dict[str, Any]) -> None:
            assert callable(options["format"]) and options["max_filesize"] == 100 * 1024 * 1024
            assert options["external_downloader_args"] == {
                "ffmpeg_o": ["-fs", str(100 * 1024 * 1024)]
            }

        def __enter__(self) -> Extractor:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            if download:
                source.write_bytes(b"source")
            return {"webpage_url": url, "duration": 259}

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(source)

    output = tmp_path / "track.mp3"
    output.write_bytes(b"audio")
    options = MediaOptions(mode=OutputMode.AUTO, policy_version=1)
    result = prepared_fixture(output, options)
    prepare = Mock(return_value=result)
    pictures = object()
    monkeypatch.setattr(download, "YoutubeDL", Extractor)
    monkeypatch.setattr(download, "MediaProcessor", lambda *_: SimpleNamespace(prepare=prepare))
    monkeypatch.setattr(download, "prepare_pictures", lambda *_: pictures)
    assert download.MediaDownloader().download(_track(), tmp_path, options) is result
    prepare.assert_called_once_with(source, tmp_path, _track(), options, pictures)


def test_download_rejects_long_audio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert not download
            return {"webpage_url": url, "duration": 1201}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)

    with pytest.raises(download.DownloadError, match="duration"):
        download.MediaDownloader().download(_track(), tmp_path)


@pytest.mark.parametrize(
    "duration", [None, True, float("nan"), float("inf"), 0, 29, 1200.01, 10**1000]
)
def test_download_rejects_unknown_or_invalid_duration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, duration: object
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert not download
            return {"webpage_url": url, "duration": duration}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(download.DownloadError, match="duration"):
        download.MediaDownloader().download(_track(), tmp_path)


def test_download_rejects_untrusted_extractor_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert not download
            return {"webpage_url": "http://169.254.169.254/latest/meta-data/", "duration": 259}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(download.DownloadError, match="source url"):
        download.MediaDownloader().download(_track(), tmp_path)


def test_download_stops_oversized_stream_without_content_length(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            self.options = options

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            if download:
                self.options["progress_hooks"][0](
                    {"status": "downloading", "downloaded_bytes": 101 * 1024 * 1024}
                )
            return {"webpage_url": url, "duration": 259}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)

    with pytest.raises(download.DownloadError, match="size limit"):
        download.MediaDownloader().download(_track(), tmp_path)


def test_download_rejects_playlist_even_if_extractor_selects_first_entry() -> None:
    with pytest.raises(download.DownloadError, match="playlist"):
        download._single_info({"entries": [{"duration": 60}]})


def test_direct_download_rejects_changed_track_before_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="dQw4w9WgXcQ",
        duration_seconds=212,
        title="Never Gonna Give You Up",
        artist="Rick Astley",
        url="https://music.youtube.com/watch?v=abcdefghijk",
        direct=True,
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("network must not be used")

    monkeypatch.setattr(download, "YoutubeDL", forbidden)
    with pytest.raises(download.DownloadError, match="identity"):
        download.MediaDownloader().download(track, tmp_path)


def test_pending_apple_job_with_former_canonical_url_preserves_identity() -> None:
    track = Track(
        provider=Provider.ITUNES,
        provider_id="1559885421",
        duration_seconds=213,
        title="Never Gonna Give You Up",
        artist="Rick Astley",
        url="https://music.apple.com/us/album/never-gonna-give-you-up/1559885420?i=1559885421",
        direct=True,
    )
    assert download.MediaDownloader._valid_direct_identity(track, track.url)
    assert not download.MediaDownloader._valid_direct_identity(
        track, "https://music.apple.com/us/song/1559885422"
    )


def test_direct_download_strips_playlist_fields_before_second_fetch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clean = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="dQw4w9WgXcQ",
        duration_seconds=212,
        title="Never Gonna Give You Up",
        artist="Rick Astley",
        url=clean,
        direct=True,
    )

    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            if download:
                assert url == clean
                raise RuntimeError("second fetch observed")
            return {"duration": 212, "webpage_url": f"{clean}&list=PL123&index=4"}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(RuntimeError, match="second fetch observed"):
        download.MediaDownloader().download(track, tmp_path)
