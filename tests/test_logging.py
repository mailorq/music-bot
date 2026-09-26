import importlib
import logging
from pathlib import Path

import httpx
import pytest

from music_bot.logging_config import configure_logging
from music_bot.models import Provider, Track


def test_telegram_token_is_absent_from_audio_and_failure_logs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    token = "123456:testtoken"
    monkeypatch.setenv("BOT_TOKEN", token)
    worker = importlib.import_module("music_bot.worker")
    configure_logging(token)
    real_client = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendAudio"):
            return httpx.Response(
                200, json={"ok": True, "result": {"audio": {"file_id": "file-id"}}}
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        worker.httpx,
        "Client",
        lambda timeout: real_client(timeout=timeout, transport=transport),
    )
    path = tmp_path / "track.mp3"
    path.write_bytes(b"sample")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        title="title",
        artist="artist",
        url="https://music.youtube.com/watch?v=sample",
    )

    assert worker._send_audio(42, track, path) == "file-id"
    worker._notify_failure(42)
    logging.getLogger("test").warning("secret seen: %s", token)

    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert "[redacted]" in output.err
    assert not logging.getLogger("aiogram.event").isEnabledFor(logging.INFO)


def test_application_file_log_is_bounded_and_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOG_SERVICE", "bot")
    monkeypatch.setenv("HOSTNAME", "test")
    configure_logging("secret-token", log_directory=tmp_path)
    logging.getLogger("test").warning("value=%s", "secret-token")

    data = (tmp_path / "bot-test.log").read_text()
    assert "secret-token" not in data
    assert "[redacted]" in data
    monkeypatch.delenv("LOG_SERVICE")
    configure_logging("")
