import pytest
from pydantic import ValidationError

from music_bot.config import Settings


def test_settings_hide_bot_token() -> None:
    settings = Settings(bot_token="test-secret")

    assert "test-secret" not in repr(settings)


def test_settings_reject_invalid_search_timeout() -> None:
    with pytest.raises(ValidationError):
        Settings(bot_token="test-secret", search_timeout_seconds=0)


@pytest.mark.parametrize("secret", ["short", "a" * 257, "a" * 31 + "!"])
def test_settings_reject_weak_webhook_secret(secret: str) -> None:
    with pytest.raises(ValidationError):
        Settings(bot_token="test-secret", webhook_secret=secret)
