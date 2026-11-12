from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DOWNLOAD_TASK_TIME_LIMIT_SECONDS = 600


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )

    database_sync_url: str = "postgresql+psycopg://music:music@localhost:5432/music"


class WorkerSettings(DatabaseSettings):
    bot_token: SecretStr | None = None
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672//"
    telegram_api_base_url: str = "https://api.telegram.org"
    telegram_timeout_seconds: float = Field(default=120, ge=1, le=120)

    @field_validator("telegram_api_base_url")
    @classmethod
    def validate_telegram_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            len(value) > 2048
            or any(character.isspace() or ord(character) < 32 for character in value)
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or "?" in value
            or "#" in value
            or "%" in parsed.netloc
            or "\\" in value
        ):
            raise ValueError("telegram api endpoint must be an http origin")
        try:
            _ = parsed.port
        except ValueError as error:
            raise ValueError("invalid telegram api port") from error
        return value.rstrip("/")


class Settings(DatabaseSettings):
    bot_token: SecretStr
    flac_delivery_enabled: bool = False
    spotify_client_id: SecretStr | None = None
    spotify_client_secret: SecretStr | None = None
    soundcloud_client_id: SecretStr | None = None
    redis_url: str = "redis://localhost:6379/0"
    cache_redis_url: str | None = None
    database_url: str = "postgresql+asyncpg://music:music@localhost:5432/music"
    search_timeout_seconds: float = Field(default=4.0, gt=0, le=30)
    max_search_results: int = Field(default=5, ge=1, le=10)
    upstream_search_per_second: int = Field(default=100, ge=1, le=10_000)
    webhook_base_url: str | None = None
    webhook_secret: SecretStr | None = None
    webhook_host: str = "0.0.0.0"
    webhook_port: int = Field(default=8080, ge=1, le=65535)
    metrics_port: int = Field(default=9100, ge=1, le=65535)

    @field_validator("webhook_secret")
    @classmethod
    def validate_webhook_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        secret = value.get_secret_value()
        if not 32 <= len(secret) <= 256 or not all(
            character.isascii() and (character.isalnum() or character in "_-")
            for character in secret
        ):
            raise ValueError("webhook secret must use 32-256 ascii letters, digits, _ or -")
        return value
