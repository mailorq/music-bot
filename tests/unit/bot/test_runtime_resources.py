import pytest
from aiohttp import web
from pydantic import SecretStr

from music_bot.bot.main import MusicBot
from music_bot.config import Settings


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_redis", [False, True])
@pytest.mark.parametrize("failed_resource", ["direct", "providers", "rate"])
async def test_shutdown_closes_all_resources_after_one_close_fails(
    shared_redis: bool, failed_resource: str
) -> None:
    calls: list[str] = []

    class Resource:
        def __init__(self, name: str) -> None:
            self.name = name

        async def aclose(self) -> None:
            calls.append(self.name)
            if self.name == failed_resource:
                raise OSError("close failed")

        async def dispose(self) -> None:
            calls.append(self.name)

    app = MusicBot.__new__(MusicBot)
    app.redis = Resource("rate")
    app.cache_redis = app.redis if shared_redis else Resource("cache")
    app.engine = Resource("database")
    app.search = Resource("providers")
    app.direct = Resource("direct")

    with pytest.raises(OSError, match="close failed") as caught:
        await app._close_resources()

    assert caught.value.__context__ is None
    assert calls == [
        "direct",
        "providers",
        "rate",
        *([] if shared_redis else ["cache"]),
        "database",
    ]


async def test_webhook_startup_failure_closes_warmed_providers_and_bot_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[web.Application] = []
    calls: list[str] = []
    app = MusicBot(
        Settings(
            _env_file=None,
            bot_token=SecretStr("123456:testtoken"),
            webhook_base_url="https://example.com",
            webhook_secret=SecretStr("x" * 32),
        )
    )

    async def warmup() -> None:
        calls.append("warmup")

    async def fail_webhook(*args: object, **kwargs: object) -> None:
        calls.append("set_webhook")
        raise OSError("telegram unavailable")

    async def close() -> None:
        calls.append("resources")

    async def close_session() -> None:
        calls.append("bot_session")

    monkeypatch.setattr(
        "music_bot.bot.main.web.run_app", lambda app, **kwargs: captured.append(app)
    )
    monkeypatch.setattr(app, "_warm_providers", warmup)
    monkeypatch.setattr(app.bot, "set_webhook", fail_webhook)
    monkeypatch.setattr(app, "_close_resources", close)
    monkeypatch.setattr(app.bot.session, "close", close_session)
    try:
        app.run_webhook()
        runner = web.AppRunner(captured[0])
        with pytest.raises(OSError, match="telegram unavailable"):
            await runner.setup()
        await runner.cleanup()
        assert calls == ["warmup", "set_webhook", "resources", "bot_session"]
    finally:
        await MusicBot._close_resources(app)


async def test_provider_warmup_failure_does_not_abort_other_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = MusicBot(
        Settings(
            _env_file=None,
            bot_token=SecretStr("123456:testtoken"),
            spotify_client_id=SecretStr("test-id"),
            spotify_client_secret=SecretStr("test-secret"),
        )
    )
    calls: list[str] = []

    async def failed() -> None:
        calls.append("failed")
        raise TimeoutError

    async def ready() -> None:
        calls.append("ready")

    monkeypatch.setattr(app.search._providers[0], "warmup", failed)
    monkeypatch.setattr(app.search._providers[-1], "warmup", ready)
    try:
        await app._warm_providers()
        assert calls == ["failed", "ready"]
    finally:
        await app._close_resources()
