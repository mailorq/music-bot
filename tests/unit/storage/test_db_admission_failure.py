import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from music_bot.models import Provider, Track
from music_bot.storage.postgres import DownloadAdmissionNotStarted, enqueue_download


@pytest.mark.asyncio
async def test_connection_failure_before_insert_is_refundable() -> None:
    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def execute(self, statement: object) -> None:
            raise SQLAlchemyError("pool unavailable")

    class Sessions:
        def begin(self) -> Session:
            return Session()

    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )
    with pytest.raises(DownloadAdmissionNotStarted):
        await enqueue_download(Sessions(), "a" * 64, 42, 42, track)


@pytest.mark.parametrize("failure", ["insert", "commit"])
async def test_alias_write_failure_keeps_uncertain_outcome(failure: str) -> None:
    duplicate = SimpleNamespace(id=uuid.uuid4(), status="pending")

    class Session:
        def __init__(self) -> None:
            self.results = iter((None, duplicate, 1, 1))
            self.executions = 0

        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: object) -> None:
            if failure == "commit" and args[0] is None:
                raise SQLAlchemyError("alias commit failed")

        async def execute(self, statement: object) -> None:
            self.executions += 1
            if failure == "insert" and self.executions == 2:
                raise SQLAlchemyError("alias insert failed")

        async def scalar(self, statement: object) -> object:
            return next(self.results)

    class Sessions:
        def begin(self) -> Session:
            return Session()

    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="dQw4w9WgXcQ",
        duration_seconds=180,
        title="Sample",
        artist="Sample",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    )
    with pytest.raises(SQLAlchemyError, match=f"alias {failure} failed"):
        await enqueue_download(Sessions(), "b" * 64, 42, 42, track, dedupe_active_track=True)
