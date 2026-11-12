import pytest
from pydantic import ValidationError

from music_bot.config import DatabaseSettings, Settings, WorkerSettings


def test_settings_hide_bot_token() -> None:
    settings = Settings(bot_token="test-secret")

    assert "test-secret" not in repr(settings)


def test_settings_reject_invalid_search_timeout() -> None:
    with pytest.raises(ValidationError):
        Settings(bot_token="test-secret", search_timeout_seconds=0)


@pytest.mark.parametrize("secret", ["short", "a" * 257, "a" * 31 + "!"])
def test_settings_reject_weak_webhook_secret(secret: str) -> None:
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, bot_token="test-secret", webhook_secret=secret)
    assert "input_value=" not in str(error.value)


def test_database_and_beat_settings_do_not_require_bot_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    assert DatabaseSettings().database_sync_url.startswith("postgresql+psycopg://")
    assert WorkerSettings(_env_file=None).bot_token is None


@pytest.mark.parametrize(
    "origin",
    [
        "https://user:pass@host",
        "https://host/path",
        "https://host?x=1",
        "https://host#fragment",
        "https://host?",
        "https://host#",
        "https://host:99999",
        "file:///tmp/x",
        "https://host\\evil",
        "https://host\n",
    ],
)
def test_telegram_api_rejects_non_origin_settings(origin: str) -> None:
    with pytest.raises(ValidationError):
        WorkerSettings(telegram_api_base_url=origin)


def test_local_telegram_api_origin_is_operator_configured() -> None:
    assert WorkerSettings(
        telegram_api_base_url="http://telegram-stub:8081/"
    ).telegram_api_base_url == ("http://telegram-stub:8081")
