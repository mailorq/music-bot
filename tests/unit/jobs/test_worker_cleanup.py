import importlib
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from music_bot.models import Provider, Track


def test_orphaned_worker_directory_is_removed_without_touching_live_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    orphan = tmp_path / "music-bot-12345-abc"
    active = tmp_path / "music-bot-54321-def"
    orphan.mkdir()
    active.mkdir()
    (orphan / "source.webm").write_bytes(b"stale")
    (active / "source.webm").write_bytes(b"active")

    def check_pid(pid: int, signal: int) -> None:
        if pid == 12345:
            raise ProcessLookupError

    monkeypatch.setattr(worker, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(worker.os, "kill", check_pid)
    worker._cleanup_orphaned_downloads()

    assert not orphan.exists()
    assert (active / "source.webm").read_bytes() == b"active"


def test_conversion_timeout_fails_job_and_removes_temporary_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456:testtoken")
    worker = importlib.import_module("music_bot.jobs.worker")
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )
    failed: list[str] = []

    @contextmanager
    def session() -> Iterator[object]:
        yield object()

    def prepare(track: Track, directory: Path, options: object) -> Path:
        (directory / "source.webm").write_bytes(b"partial")
        raise subprocess.TimeoutExpired("media job", 450)

    monkeypatch.setattr(worker, "sessions", session)
    monkeypatch.setattr(
        worker,
        "claim_download",
        lambda *args: SimpleNamespace(
            status="processing",
            attempts=1,
            chat_id=42,
            track_data=track.model_dump(mode="json"),
            media_options={},
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ),
    )
    monkeypatch.setattr(worker, "_prepare_media", prepare)
    monkeypatch.setattr(
        worker, "TemporaryDirectory", lambda prefix: TemporaryDirectory(prefix=prefix, dir=tmp_path)
    )
    monkeypatch.setattr(worker, "fail_download", lambda *args: failed.append(args[3]))
    monkeypatch.setattr(worker, "_notify_failure", lambda *args: None)
    monkeypatch.setattr(worker, "_cleanup_orphaned_downloads", lambda: None)

    worker.run_download(str(uuid.uuid4()))

    assert failed == ["TimeoutExpired"]
    assert list(tmp_path.iterdir()) == []
