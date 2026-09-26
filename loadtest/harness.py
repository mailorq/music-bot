import hashlib

from aiogram.client.telegram import TelegramAPIServer

from music_bot.config import Settings
from music_bot.logging_config import configure_logging
from music_bot.main import MusicBot
from music_bot.metrics import start_metrics
from music_bot.models import Provider, Track
from music_bot.search import SearchService


class SyntheticProvider:
    def __init__(self, name: Provider) -> None:
        self.name = name

    def search(self, query: str, limit: int) -> list[Track]:
        lower = query.casefold()
        if self.name is Provider.YOUTUBE_MUSIC and any(
            source in lower for source in ("itunes", "bandcamp", "fallback")
        ):
            return []
        if self.name is Provider.ITUNES and "itunes" not in lower:
            return []
        if self.name is Provider.BANDCAMP and "bandcamp" not in lower:
            return []
        if self.name is Provider.YOUTUBE and "fallback" not in lower:
            return []
        identifier = hashlib.sha256(query.encode()).hexdigest()[:11]
        urls = {
            Provider.YOUTUBE_MUSIC: f"https://music.youtube.com/watch?v={identifier}",
            Provider.ITUNES: f"https://music.apple.com/us/song/{identifier}",
            Provider.BANDCAMP: f"https://artist.bandcamp.com/track/{identifier}",
            Provider.YOUTUBE: f"https://www.youtube.com/watch?v={identifier}",
        }
        return [
            Track(
                provider=self.name,
                provider_id=identifier,
                duration_seconds=259,
                title=query,
                artist="load test",
                url=urls[self.name],
            )
        ][:limit]


def run() -> None:
    settings = Settings()
    configure_logging(settings.bot_token.get_secret_value())
    start_metrics(settings.metrics_port)
    app = MusicBot(settings)
    app.bot.session.api = TelegramAPIServer.from_base("http://telegram-stub:8081")
    app.search = SearchService(
        [
            SyntheticProvider(Provider.YOUTUBE_MUSIC),
            SyntheticProvider(Provider.ITUNES),
            SyntheticProvider(Provider.BANDCAMP),
        ],
        youtube_fallback=SyntheticProvider(Provider.YOUTUBE),
        admit=app._admit_provider,
        timeout_seconds=2,
    )
    app.run_webhook()


if __name__ == "__main__":
    run()
