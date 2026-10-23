import uuid
from unittest.mock import AsyncMock, Mock

import pytest

from music_bot.jobs import admission
from music_bot.media.contracts import MediaOptions, OutputMode
from music_bot.models import Provider, Track
from music_bot.storage.postgres import EnqueuedDownload


async def test_busy_compact_does_not_open_database_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    source = AsyncMock()
    monkeypatch.setattr(admission, "compact_download_source", source)
    limiter = AsyncMock()
    service = admission.DownloadAdmission(Mock(), limiter, max_concurrent=1)
    await service._slots.acquire()
    try:
        result = await service.admit_compact(user_id=1, chat_id=1, parent_id=uuid.uuid4())
        assert result.kind == "busy"
        source.assert_not_awaited()
        limiter.reserve_download.assert_not_awaited()
    finally:
        service._slots.release()


async def test_unavailable_parent_does_not_spend_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admission, "compact_download_source", AsyncMock(return_value=None))
    limiter = AsyncMock()
    service = admission.DownloadAdmission(Mock(), limiter, max_concurrent=1)
    result = await service.admit_compact(user_id=1, chat_id=1, parent_id=uuid.uuid4())
    assert result.kind == "expired" and not service._slots.locked()
    limiter.reserve_download.assert_not_awaited()


async def test_compact_replay_uses_durable_identity_and_releases_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="Song",
        artist="Artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=30,
    )
    options = MediaOptions(
        mode=OutputMode.COMPACT, policy_version=1, compact_reference_bytes=1000000
    )
    source = AsyncMock(return_value=(track, options))
    status = AsyncMock(side_effect=[None, "pending"])
    enqueue = AsyncMock(return_value=EnqueuedDownload(uuid.uuid4(), "pending", True))
    monkeypatch.setattr(admission, "compact_download_source", source)
    monkeypatch.setattr(admission, "get_download_status", status)
    monkeypatch.setattr(admission, "enqueue_download", enqueue)
    limiter = AsyncMock()
    limiter.reserve_download.return_value = 1
    service = admission.DownloadAdmission(Mock(), limiter, max_concurrent=1)
    parent = uuid.uuid4()
    assert (await service.admit_compact(user_id=1, chat_id=1, parent_id=parent)).kind == "created"
    assert (await service.admit_compact(user_id=1, chat_id=1, parent_id=parent)).kind == "existing"
    assert status.await_args_list[0].args == status.await_args_list[1].args
    assert enqueue.await_args.kwargs["media_options"] == options
    limiter.reserve_download.assert_awaited_once()
    assert not service._slots.locked()
