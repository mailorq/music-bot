import importlib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from music_bot.media.upload import open_upload
from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadJob
from tests.media_fixtures import prepared_fixture


def test_worker_sends_mp3_and_reads_file_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    audio_path = tmp_path / "track.mp3"
    audio_path.write_bytes(b"mp3-data")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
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

        def iter_bytes(self, chunk_size: int) -> Iterator[bytes]:
            yield b'{"ok":true,"result":{"audio":{"file_id":"telegram-file-id"}}}'

    class FakeClient:
        def __init__(self, timeout: int, trust_env: bool) -> None:
            assert timeout == 120
            assert not trust_env

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, data: dict[str, str], files: dict[str, Any]) -> FakeResponse:
            assert url.endswith("/sendAudio")
            assert data == {
                "chat_id": "42",
                "title": "Wonderwall",
                "performer": "Oasis",
                "duration": "30",
                "caption": "MP3 - Audio at 192 kbps",
            }
            assert files["audio"][0] == "track.mp3"
            assert files["audio"][2] == "audio/mpeg"
            assert files["audio"][1].read() == b"mp3-data"
            return FakeResponse()

        @contextmanager
        def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[FakeResponse]:
            yield self.post(url, **kwargs)

    monkeypatch.setattr(worker.httpx, "Client", FakeClient)

    with open_upload(tmp_path, prepared_fixture(audio_path)) as media:
        assert worker._send_audio(42, track, media, uuid.uuid4()) == "telegram-file-id"


@pytest.mark.parametrize("retry_after,expected_delay", [(15, 15), (300, 300), (301, None)])
def test_telegram_429_respects_retry_after_and_queue_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retry_after: int, expected_delay: int | None
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    audio_path = tmp_path / "track.mp3"
    audio_path.write_bytes(b"mp3-data")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )

    class FakeResponse:
        status_code = 429

        def iter_bytes(self, chunk_size: int) -> Iterator[bytes]:
            yield f'{{"parameters":{{"retry_after":{retry_after}}}}}'.encode()

    class FakeClient:
        def __init__(self, timeout: int, trust_env: bool) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, data: dict[str, str], files: dict[str, Any]) -> FakeResponse:
            return FakeResponse()

        @contextmanager
        def stream(self, method: str, url: str, **kwargs: Any) -> Iterator[FakeResponse]:
            yield self.post(url, **kwargs)

    monkeypatch.setattr(worker.httpx, "Client", FakeClient)
    with (
        open_upload(tmp_path, prepared_fixture(audio_path)) as media,
        pytest.raises(worker.DeliveryRateLimitedError) as error,
    ):
        worker._send_audio(42, track, media, uuid.uuid4())
    assert error.value.delay_seconds == expected_delay


def test_exhausted_claim_notifies_without_media_work(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = importlib.import_module("music_bot.jobs.worker")
    now = datetime.now(UTC)
    job_id = uuid.uuid4()
    job = DownloadJob(
        id=job_id,
        request_key="key",
        user_id=42,
        chat_id=42,
        track_data={},
        status="failed",
        attempts=3,
        error_code="attempt_limit",
        available_at=now,
        next_dispatch_at=now,
        created_at=now,
        updated_at=now,
    )
    claim = MagicMock(return_value=job)
    notify = MagicMock()
    download = MagicMock()
    monkeypatch.setattr(worker, "sessions", MagicMock())
    monkeypatch.setattr(worker, "claim_download", claim)
    monkeypatch.setattr(worker, "_notify_failure", notify)
    monkeypatch.setattr(worker, "_prepare_media", download)

    worker.run_download(str(job_id))

    claim.assert_called_once()
    notify.assert_called_once_with(42)
    download.assert_not_called()
