import json
import shutil
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx
import pytest

from music_bot.media import artwork
from music_bot.media.deadline import media_deadline

_URL = "https://i.scdn.co/image/sample"


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "body": b"\x89PNG\r\n\x1a\n" + b"sample",
        "headers": {"content-type": "image/png"},
        "closed": 0,
        "probes": [],
    }
    client_type = httpx.Client

    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            if state.get("delay"):
                time.sleep(state["delay"])
            yield state["body"]

        def close(self) -> None:
            state["closed"] += 1

    def request(req: httpx.Request) -> httpx.Response:
        assert req.headers["accept-encoding"] == "identity"
        return httpx.Response(200, stream=Stream(), headers=state["headers"])

    def client(**kwargs: Any) -> httpx.Client:
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return client_type(**kwargs, transport=httpx.MockTransport(request))

    def probe(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        state["probes"].append(command)
        assert kwargs["timeout"] == 5
        assert command[command.index("-f") + 1] == "png_pipe"
        return subprocess.CompletedProcess(command, 0, stdout=state.get("probe", "png,640,640"))

    monkeypatch.setattr(artwork, "media_deadline", nullcontext)
    monkeypatch.setattr(artwork.httpx, "Client", client)
    monkeypatch.setattr(artwork.subprocess, "run", probe)
    return state


def test_valid_cover_closed_and_native_probe_bounded(
    network: dict[str, Any], tmp_path: Path
) -> None:
    result = artwork.fetch_artwork(_URL, tmp_path, "ffprobe")
    assert result is not None and result.read_bytes() == network["body"]
    assert network["closed"] == 1
    command = network["probes"][0]
    assert command.index("-max_pixels") < command.index("-i")
    assert command[command.index("-codec_whitelist") + 1] == "png"


@pytest.mark.parametrize(
    "case", ["gzip", "large", "wrong_signature", "huge_pixels", "bad_probe", "wrong_codec"]
)
def test_invalid_cover_falls_back(network: dict[str, Any], tmp_path: Path, case: str) -> None:
    if case == "gzip":
        network["headers"]["content-encoding"] = "gzip"
    elif case == "large":
        network["body"] += b"x" * (2 * 1024 * 1024)
    elif case == "wrong_signature":
        network["body"] = b"#EXTM3U\nfile:///etc/passwd"
    else:
        network["probe"] = {
            "huge_pixels": "png,5000,5000",
            "bad_probe": "png,none,0",
            "wrong_codec": "h264,640,640",
        }[case]
    assert artwork.fetch_artwork(_URL, tmp_path, "ffprobe") is None
    assert network["closed"] == 1
    if case in {"gzip", "large", "wrong_signature"}:
        assert not network["probes"]


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1/a",
        "https://user@i.scdn.co/a",
        "https://i.scdn.co:443/a",
        "http://i.scdn.co/a",
    ],
)
def test_untrusted_cover_never_calls_network(
    network: dict[str, Any], tmp_path: Path, url: str
) -> None:
    assert artwork.fetch_artwork(url, tmp_path, "ffprobe") is None
    assert network["closed"] == 0 and network["probes"] == []


@pytest.mark.skipif(sys.platform == "win32", reason="production deadline requires posix signals")
def test_slow_cover_releases_http_stream(
    network: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    network["delay"] = 5
    monkeypatch.setattr(artwork, "media_deadline", lambda: media_deadline(0.05))
    assert artwork.fetch_artwork(_URL, tmp_path, "ffprobe") is None
    assert network["closed"] == 1 and network["probes"] == []


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or sys.platform == "win32",
    reason="native production image required",
)
@pytest.mark.parametrize(
    ("suffix", "size", "frames"),
    [("png", 64, 1), ("jpg", 64, 1), ("webp", 64, 1), ("png", 2050, 1), ("jpg", 64, 2)],
)
def test_native_cover_and_mp3_attachment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, suffix: str, size: int, frames: int
) -> None:
    from music_bot.media.contracts import AudioFormat
    from music_bot.media.pictures import prepare_pictures
    from music_bot.media.probe import probe_audio
    from music_bot.media.processing import MediaProcessor, ProcessingPlan
    from music_bot.models import Provider, Track

    image = tmp_path / f"sample.{suffix}"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=red:s={size}x{size}",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            str(image),
        ],
        check=True,
        timeout=5,
    )
    data = image.read_bytes() * frames
    client_type = httpx.Client

    class Raw(httpx.SyncByteStream):
        def __iter__(self):
            yield data

    monkeypatch.setattr(
        artwork.httpx,
        "Client",
        lambda **kwargs: client_type(
            **kwargs,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, stream=Raw(), headers={"content-type": artwork._FORMATS[f".{suffix}"][0]}
                )
            ),
        ),
    )
    cover = artwork.fetch_artwork(_URL, tmp_path, "ffprobe")
    if size > 2048:
        assert cover is None
        return
    assert cover is not None
    source = tmp_path / "source.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=30",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            str(source),
        ],
        check=True,
        timeout=5,
    )
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )
    output = tmp_path / "track.mp3"
    pictures = prepare_pictures(_URL, tmp_path, "ffmpeg", "ffprobe")
    MediaProcessor().convert(
        source,
        output,
        track,
        probe_audio(source),
        ProcessingPlan(AudioFormat.MP3, "transcoded", "legacy", 192),
        pictures.embedded,
    )
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height:stream_disposition=attached_pic:format=duration",
            "-of",
            "json",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    media = json.loads(probe.stdout)
    stream = media["streams"][0]
    assert stream["codec_name"] == "mjpeg" and stream["width"] == stream["height"] == 64
    assert stream["disposition"]["attached_pic"] == 1
    assert 30 <= float(media["format"]["duration"]) <= 30.1
