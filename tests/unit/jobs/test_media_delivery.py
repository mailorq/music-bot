import importlib
import uuid
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from music_bot.media.contracts import (
    AudioFormat,
    MediaOptions,
    OutputMode,
    PreparedMedia,
    write_prepared,
)
from music_bot.media.errors import DownloadError
from music_bot.media.upload import open_upload
from music_bot.models import Provider, Track


def _prepared(format: AudioFormat = AudioFormat.MP3) -> PreparedMedia:
    return PreparedMedia(
        format=format,
        codec={AudioFormat.MP3: "mp3", AudioFormat.M4A: "aac", AudioFormat.FLAC: "flac"}[format],
        duration_seconds=30.0,
        sample_rate=48000,
        channels=2,
        bit_depth=24 if format is AudioFormat.FLAC else None,
        size_bytes=10,
        processing="copy",
        reason="preserved",
        mode=OutputMode.AUTO,
    )


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )


@pytest.mark.parametrize("format", list(AudioFormat))
def test_all_formats_use_audio_method_and_explicit_duration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, format: AudioFormat
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    prepared = _prepared(format)
    (tmp_path / prepared.filename).write_bytes(b"0123456789")
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path.endswith("/sendAudio")
        body = request.read()
        assert f'filename="{prepared.filename}"'.encode() in body
        assert prepared.mime_type.encode() in body
        assert b'name="duration"\r\n\r\n30\r\n' in body
        return httpx.Response(200, json={"ok": True, "result": {"audio": {"file_id": "confirmed"}}})

    client = httpx.Client
    monkeypatch.setattr(
        worker.httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with open_upload(tmp_path, prepared) as upload:
        assert worker._send_audio(42, _track(), upload, uuid.uuid4()) == "confirmed"
    assert len(seen) == 1 and upload.audio.closed


def test_size_change_on_open_descriptor_prevents_post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    prepared = _prepared()
    path = tmp_path / prepared.filename
    path.write_bytes(b"0123456789")
    client = Mock()
    monkeypatch.setattr(worker.httpx, "Client", client)
    with open_upload(tmp_path, prepared) as upload:
        with path.open("ab") as changed:
            changed.write(b"x")
        with pytest.raises(DownloadError, match="size changed"):
            worker._send_audio(42, _track(), upload, uuid.uuid4())
    client.assert_not_called()


@pytest.mark.parametrize("flac,wrong_mode", [(True, False), (False, True)])
def test_sidecar_must_respect_durable_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flac: bool, wrong_mode: bool
) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    prepared = _prepared(AudioFormat.FLAC if flac else AudioFormat.MP3)
    (tmp_path / prepared.filename).write_bytes(b"0123456789")
    write_prepared(tmp_path, prepared)
    monkeypatch.setattr(worker, "run_python_sync", lambda *args, **kwargs: None)
    options = MediaOptions() if wrong_mode else MediaOptions(mode=OutputMode.AUTO, policy_version=1)
    with pytest.raises(RuntimeError, match="violates requested profile"):
        worker._prepare_media(_track(), tmp_path, options)
