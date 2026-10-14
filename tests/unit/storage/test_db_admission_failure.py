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
