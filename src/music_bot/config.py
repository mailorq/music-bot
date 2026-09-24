from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    bot_token: SecretStr
    spotify_client_id: SecretStr | None = None
    spotify_client_secret: SecretStr | None = None
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql+asyncpg://music:music@localhost:5432/music"
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672//"
    search_timeout_seconds: float = Field(default=4.0, gt=0, le=30)
    max_search_results: int = Field(default=5, ge=1, le=10)
