import pytest

from music_bot.main import MusicBot


@pytest.mark.asyncio
async def test_shutdown_closes_all_resources_after_one_close_fails() -> None:
    calls: list[str] = []

    class Resource:
        def __init__(self, name: str, fail: bool = False) -> None:
            self.name = name
            self.fail = fail

        async def aclose(self) -> None:
            calls.append(self.name)
            if self.fail:
                raise OSError("close failed")

        async def dispose(self) -> None:
            calls.append(self.name)

    app = MusicBot.__new__(MusicBot)
    app.redis = Resource("rate", fail=True)
    app.cache_redis = Resource("cache")
    app.engine = Resource("database")
    app.search = Resource("providers")

    with pytest.raises(OSError, match="close failed"):
        await app._close_resources()

    assert calls == ["providers", "rate", "cache", "database"]
