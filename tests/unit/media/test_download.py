import subprocess
from pathlib import Path
from typing import Any

import pytest

from music_bot.media import download
from music_bot.models import Provider, Track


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


@pytest.mark.parametrize("wrong_duration", [60, None, True, float("nan"), 1201, 10**1000])
def test_catalog_audio_skips_duration_mismatch(
    monkeypatch: pytest.MonkeyPatch, wrong_duration: object
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            return {
                "entries": [
                    {
                        "title": "Oasis Wonderwall",
                        "duration": wrong_duration,
                        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
                    },
                    {
                        "title": "Oasis Wonderwall",
                        "duration": 259,
                        "webpage_url": "https://www.youtube.com/watch?v=ZrOKjDZOtkA",
                    },
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    assert download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY)).endswith("ZrOKjDZOtkA")


@pytest.mark.parametrize(("probed_duration", "valid"), [(259, True), (10, False)])
def test_download_uses_native_mp3_encoder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, probed_duration: int, valid: bool
) -> None:
    calls: list[list[str]] = []

    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            self.path = tmp_path / "source.webm"
            assert options["external_downloader_args"] == {
                "ffmpeg_o": ["-fs", str(100 * 1024 * 1024)]
            }

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            if download:
                self.path.write_bytes(b"source")
            return {"webpage_url": url, "duration": 259}

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(self.path)

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if command[0] == "ffmpeg":
            Path(command[-1]).write_bytes(b"mp3")
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 0, stdout=f"mp3,44100\n{probed_duration}.0\n")

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    monkeypatch.setattr(download.subprocess, "run", fake_run)

    if valid:
        assert download.Mp3Downloader().download(_track(), tmp_path).name == "track.mp3"
    else:
        with pytest.raises(download.DownloadError, match="invalid mp3 output"):
            download.Mp3Downloader().download(_track(), tmp_path)
    assert "libmp3lame" in calls[0]
    assert "-f" in calls[0]
    assert "file,pipe" in calls[0]
    assert calls[1][0] == "ffprobe"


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
        download.Mp3Downloader().download(_track(), tmp_path)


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
        download.Mp3Downloader().download(_track(), tmp_path)


def test_spotify_source_requires_matching_title(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert url.startswith("ytsearch3:")
            return {
                "entries": [
                    {
                        "title": "completely different music",
                        "webpage_url": "https://www.youtube.com/watch?v=ZrOKjDZOtkA",
                    }
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)

    with pytest.raises(download.DownloadError, match="matching"):
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))


def test_spotify_source_rejects_karaoke_result(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            return {
                "entries": [
                    {
                        "title": "Oasis Wonderwall karaoke instrumental",
                        "webpage_url": "https://www.youtube.com/watch?v=sample",
                    }
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(download.DownloadError, match="matching"):
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))


@pytest.mark.parametrize("suffix", ["remix", "slowed", "instrumental", "live", "cover"])
def test_spotify_source_rejects_extra_version_terms(
    monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            return {
                "entries": [
                    {
                        "title": f"Oasis Wonderwall {suffix}",
                        "webpage_url": "https://www.youtube.com/watch?v=sample",
                    }
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(download.DownloadError, match="matching"):
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))


def test_spotify_source_accepts_exact_title_with_presentation_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            return {
                "entries": [
                    {
                        "title": "Oasis Wonderwall (Official Audio)",
                        "duration": 259,
                        "webpage_url": "https://www.youtube.com/watch?v=sample",
                    }
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    assert (
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))
        == "https://www.youtube.com/watch?v=sample"
    )


def test_spotify_source_skips_matching_result_without_valid_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            return {
                "entries": [
                    {"title": "Oasis Wonderwall"},
                    {
                        "title": "Oasis Wonderwall Official Audio",
                        "duration": 259,
                        "webpage_url": "https://www.youtube.com/watch?v=sample",
                    },
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    assert (
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))
        == "https://www.youtube.com/watch?v=sample"
    )


@pytest.mark.parametrize(
    ("artist", "title", "candidate"),
    [
        ("!!!", "!!!", "Official Audio"),
        ("Oasis", "!!!", "Oasis Official Audio"),
        ("___", "Wonderwall", "___ Wonderwall Official Audio"),
    ],
)
def test_spotify_source_requires_meaningful_artist_and_title(
    monkeypatch: pytest.MonkeyPatch, artist: str, title: str, candidate: str
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            return {
                "entries": [
                    {
                        "title": candidate,
                        "webpage_url": "https://www.youtube.com/watch?v=sample",
                    }
                ]
            }

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    track = Track.model_validate(
        {**_track(Provider.SPOTIFY).model_dump(), "artist": artist, "title": title}
    )
    with pytest.raises(download.DownloadError, match="matching"):
        download.Mp3Downloader()._source_url(track)


@pytest.mark.parametrize(
    "source_url",
    [
        "https://www.youtube.com:444/watch?v=sample",
        "https://user@www.youtube.com/watch?v=sample",
    ],
)
def test_spotify_source_rejects_custom_port_and_credentials(
    monkeypatch: pytest.MonkeyPatch, source_url: str
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, Any]:
            assert url.startswith("ytsearch3:")
            return {"entries": [{"title": "Oasis Wonderwall", "webpage_url": source_url}]}

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    with pytest.raises(download.DownloadError, match="invalid audio source"):
        download.Mp3Downloader()._source_url(_track(Provider.SPOTIFY))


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
        download.Mp3Downloader().download(_track(), tmp_path)


def test_invalid_cover_retries_conversion_without_cover(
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
            if download:
                (tmp_path / "source.webm").write_bytes(b"audio")
            return {"webpage_url": url, "duration": 60}

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return str(tmp_path / "source.webm")

    artwork = tmp_path / "artwork"
    artwork.write_bytes(b"invalid image")
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "ffprobe":
            return subprocess.CompletedProcess(command, 0, stdout="mp3,44100\n60.0\n")
        calls.append(command)
        if str(artwork) in command:
            raise subprocess.CalledProcessError(1, command)
        Path(command[-1]).write_bytes(b"mp3")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(download, "YoutubeDL", FakeYdl)
    monkeypatch.setattr(download.subprocess, "run", fake_run)
    monkeypatch.setattr(download.Mp3Downloader, "_download_artwork", lambda *args: artwork)

    assert download.Mp3Downloader().download(_track(), tmp_path).name == "track.mp3"
    assert len(calls) == 2
    assert str(artwork) not in calls[1]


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
        download.Mp3Downloader().download(_track(), tmp_path)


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
        download.Mp3Downloader().download(track, tmp_path)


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
    assert download.Mp3Downloader._valid_direct_identity(track, track.url)
    assert not download.Mp3Downloader._valid_direct_identity(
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
        download.Mp3Downloader().download(track, tmp_path)
