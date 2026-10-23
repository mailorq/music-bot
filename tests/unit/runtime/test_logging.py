import importlib
import logging
import multiprocessing
import time
import uuid
from collections.abc import Iterator
from multiprocessing.synchronize import Event
from pathlib import Path

import httpx
import pytest
from concurrent_log_handler import ConcurrentRotatingFileHandler

from music_bot.media.upload import open_upload
from music_bot.models import Provider, Track
from music_bot.runtime.logging import configure_logging, shutdown_logging
from tests.media_fixtures import prepared_fixture


@pytest.fixture(autouse=True)
def close_log_writer() -> Iterator[None]:
    yield
    assert shutdown_logging()


def _write_concurrent_logs(path: str, label: str, gate: Event) -> None:
    handler = ConcurrentRotatingFileHandler(path, maxBytes=1024, backupCount=12)
    logger = logging.getLogger(f"rotation-{label}")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    gate.wait()
    for index in range(20):
        logger.info("%s:%d:%s", label, index, "x" * 48)
        time.sleep(0.001)
    handler.close()


def test_concurrent_rotation_keeps_both_worker_streams(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    gate = context.Event()
    path = str(tmp_path / "shared.log")
    children = [
        context.Process(target=_write_concurrent_logs, args=(path, label, gate))
        for label in ("first", "second")
    ]
    for child in children:
        child.start()
    gate.set()
    for child in children:
        child.join(timeout=10)
        assert child.exitcode == 0
    lines = [
        line
        for log_path in tmp_path.glob("shared.log*")
        for line in log_path.read_text().splitlines()
    ]
    assert set(lines) == {
        f"{label}:{index}:{'x' * 48}" for label in ("first", "second") for index in range(20)
    }


def test_alloy_reads_each_application_log() -> None:
    configuration = Path("observability/alloy.alloy").read_text()
    for service in ("bot", "worker", "dispatcher", "beat"):
        assert f"/var/log/music-bot/{service}.log*" in configuration


def test_telegram_token_is_absent_from_audio_and_failure_logs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    token = "123456:testtoken"
    monkeypatch.setenv("BOT_TOKEN", token)
    worker = importlib.import_module("music_bot.jobs.worker")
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
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    path = tmp_path / "track.mp3"
    path.write_bytes(b"sample")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="title",
        artist="artist",
        url="https://music.youtube.com/watch?v=sample",
    )

    with open_upload(tmp_path, prepared_fixture(path)) as media:
        assert worker._send_audio(42, track, media, uuid.uuid4()) == "file-id"
    worker._notify_failure(42)
    logging.getLogger("test").warning("secret seen: %s", token)
    assert shutdown_logging()

    output = capsys.readouterr()
    assert token not in output.out + output.err
    assert "[redacted]" in output.err
    assert not logging.getLogger("aiogram.event").isEnabledFor(logging.INFO)


def test_application_file_log_is_bounded_and_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOG_SERVICE", "bot")
    monkeypatch.setenv("HOSTNAME", "first")
    configure_logging("secret-token", log_directory=tmp_path)
    logging.getLogger("test").warning("value=%s", "secret-token")
    monkeypatch.setenv("HOSTNAME", "second")
    configure_logging("secret-token", log_directory=tmp_path)
    logging.getLogger("test").warning("another value 日本語")
    assert shutdown_logging()

    data = (tmp_path / "bot.log").read_text(encoding="utf-8")
    assert "secret-token" not in data
    assert "[redacted]" in data
    assert "日本語" in data
    assert sorted(path.name for path in tmp_path.iterdir()) == [".__bot.lock", "bot.log"]
    monkeypatch.delenv("LOG_SERVICE")
    configure_logging("")
