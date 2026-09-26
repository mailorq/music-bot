import hashlib

from aiogram.client.telegram import TelegramAPIServer

from music_bot.config import Settings
from music_bot.logging_config import configure_logging
from music_bot.main import MusicBot
from music_bot.metrics import start_metrics
from music_bot.models import Provider, Track
from music_bot.search import SearchService


class SyntheticProvider:
    name = Provider.YOUTUBE_MUSIC

    def search(self, query: str, limit: int) -> list[Track]:
        identifier = hashlib.sha256(query.encode()).hexdigest()[:11]
        return [
            Track(
                provider=self.name,
                provider_id=identifier,
                duration_seconds=259,
                title=query,
                artist="load test",
                url=f"https://music.youtube.com/watch?v={identifier}",
            )
        ][:limit]


def run() -> None:
    settings = Settings()
    configure_logging(settings.bot_token.get_secret_value())
    start_metrics(settings.metrics_port)
    app = MusicBot(settings)
    app.bot.session.api = TelegramAPIServer.from_base("http://telegram-stub:8081")
    app.search = SearchService([SyntheticProvider()], timeout_seconds=2)
    app.run_webhook()


if __name__ == "__main__":
    run()
