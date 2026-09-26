import importlib
from pathlib import Path
from typing import Any

import pytest

from music_bot.models import Provider, Track


def test_worker_sends_mp3_and_reads_file_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.worker")
    audio_path = tmp_path / "track.mp3"
    audio_path.write_bytes(b"mp3-data")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=ZrOKjDZOtkA",
    )

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"ok": True, "result": {"audio": {"file_id": "telegram-file-id"}}}

    class FakeClient:
        def __init__(self, timeout: int) -> None:
            assert timeout == 120

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, data: dict[str, str], files: dict[str, Any]) -> FakeResponse:
            assert url.endswith("/sendAudio")
            assert data == {"chat_id": "42", "title": "Wonderwall", "performer": "Oasis"}
            assert files["audio"][0] == "track.mp3"
            assert files["audio"][2] == "audio/mpeg"
            assert files["audio"][1].read() == b"mp3-data"
            return FakeResponse()

    monkeypatch.setattr(worker.httpx, "Client", FakeClient)

    assert worker._send_audio(42, track, audio_path) == "telegram-file-id"


def test_telegram_429_schedules_bounded_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.worker")
    audio_path = tmp_path / "track.mp3"
    audio_path.write_bytes(b"mp3-data")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )

    class FakeResponse:
        status_code = 429

        def json(self) -> dict[str, Any]:
            return {"parameters": {"retry_after": 900}}

    class FakeClient:
        def __init__(self, timeout: int) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, data: dict[str, str], files: dict[str, Any]) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(worker.httpx, "Client", FakeClient)
    with pytest.raises(worker.RetryableDeliveryError) as error:
        worker._send_audio(42, track, audio_path)
    assert error.value.delay_seconds == 300
