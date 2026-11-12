import importlib
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from music_bot.config import WorkerSettings
from music_bot.media.upload import open_upload
from music_bot.models import Provider, Track
from tests.media_fixtures import prepare_fixture, prepared_fixture


@pytest.fixture(autouse=True)
def delivery_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")


def _track() -> Track:
    return Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        title="sample",
        artist="sample",
        duration_seconds=30,
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        direct=True,
    )


@pytest.mark.parametrize(
    "error_type,expected",
    [
        (httpx.ReadError, "delivery_unknown"),
        (httpx.WriteError, "delivery_unknown"),
        (httpx.ReadTimeout, "delivery_unknown"),
        (httpx.WriteTimeout, "delivery_unknown"),
        (httpx.RemoteProtocolError, "delivery_unknown"),
        (None, "telegram_rate_limited"),
    ],
)
def test_terminal_delivery_failure_does_not_notify_or_retry(
    monkeypatch: pytest.MonkeyPatch, error_type: type[httpx.RequestError] | None, expected: str
) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    job = MagicMock(
        status="processing",
        attempts=1,
        chat_id=42,
        track_data=_track().model_dump(mode="json"),
        media_options={},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    marker = MagicMock()
    failed = MagicMock()
    notify = MagicMock()
    send = MagicMock(
        side_effect=worker.DeliveryRateLimitedError(None)
        if error_type is None
        else error_type("peer disconnected")
    )
    monkeypatch.setattr(worker, "sessions", MagicMock())
    monkeypatch.setattr(worker, "claim_download", lambda *args: job)
    monkeypatch.setattr(worker, "mark_delivery_started", marker)
    monkeypatch.setattr(worker, "_prepare_media", prepare_fixture)
    monkeypatch.setattr(worker, "_send_audio", send)
    monkeypatch.setattr(worker, "fail_download", failed)
    monkeypatch.setattr(worker, "_notify_failure", notify)
    worker.run_download(str(uuid.uuid4()))
    marker.assert_called_once()
    send.assert_called_once()
    assert failed.call_args.args[3] == expected
    assert failed.call_args.kwargs.get("retry_delay_seconds") is None
    notify.assert_not_called()


def test_uncommitted_delivery_marker_prevents_network_send(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    job = MagicMock(
        status="processing",
        attempts=1,
        chat_id=42,
        track_data=_track().model_dump(mode="json"),
        media_options={},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    send = MagicMock()
    monkeypatch.setattr(worker, "sessions", MagicMock())
    monkeypatch.setattr(worker, "claim_download", lambda *args: job)
    monkeypatch.setattr(
        worker, "mark_delivery_started", MagicMock(side_effect=RuntimeError("expired"))
    )
    monkeypatch.setattr(worker, "_prepare_media", prepare_fixture)
    monkeypatch.setattr(worker, "_send_audio", send)
    monkeypatch.setattr(worker, "fail_download", MagicMock())
    monkeypatch.setattr(worker, "_notify_failure", MagicMock())
    worker.run_download(str(uuid.uuid4()))
    send.assert_not_called()


def test_post_send_database_failure_retries_only_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    job = MagicMock(
        status="processing",
        attempts=1,
        chat_id=42,
        track_data=_track().model_dump(mode="json"),
        media_options={},
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    send = MagicMock(return_value="file-id")
    finish = MagicMock(side_effect=OperationalError("commit", {}, None))
    monkeypatch.setattr(worker, "sessions", MagicMock())
    monkeypatch.setattr(worker, "claim_download", lambda *args: job)
    monkeypatch.setattr(worker, "mark_delivery_started", MagicMock())
    monkeypatch.setattr(worker, "_prepare_media", prepare_fixture)
    monkeypatch.setattr(worker, "_send_audio", send)
    monkeypatch.setattr(worker, "finish_download", finish)
    worker.run_download(str(uuid.uuid4()))
    send.assert_called_once()
    assert finish.call_count == 2


@pytest.mark.parametrize(
    "status,body",
    [
        (200, b"{"),
        (200, b'{"ok":true,"result":{"audio":{"file_id":""}}}'),
        (200, b"x" * 65537),
        (502, b"bad gateway"),
    ],
    ids=["invalid_json", "empty_file_id", "oversized", "gateway_error"],
)
def test_unconfirmed_delivery_response_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, body: bytes
) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    original = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(status, content=body))
    monkeypatch.setattr(worker, "settings", WorkerSettings(bot_token="123456:testtoken"))
    monkeypatch.setattr(
        worker.httpx, "Client", lambda **kwargs: original(transport=transport, **kwargs)
    )
    path = tmp_path / "track.mp3"
    path.write_bytes(b"sample")
    with (
        open_upload(tmp_path, prepared_fixture(path)) as media,
        pytest.raises(worker.DeliveryUnknownError),
    ):
        worker._send_audio(42, _track(), media, uuid.uuid4())
