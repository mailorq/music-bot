import asyncio
import hashlib
from typing import cast

from aiogram.client.telegram import TelegramAPIServer
from prometheus_client import Gauge
from sqlalchemy.pool import AsyncAdaptedQueuePool

from music_bot.bot.main import MusicBot
from music_bot.catalog.direct import DirectResolver
from music_bot.catalog.search import SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.config import Settings
from music_bot.models import DirectTrackUrl, Provider, Track
from music_bot.runtime.logging import configure_logging
from music_bot.runtime.metrics import start_metrics


class SyntheticProvider:
    def __init__(self, name: Provider) -> None:
        self.name = name

    async def asearch(self, query: str, limit: int) -> list[Track]:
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


class SyntheticDirectResolver(DirectResolver):
    async def _resolve(self, direct: DirectTrackUrl) -> Track:
        return Track(
            provider=direct.provider,
            provider_id=direct.track_id,
            duration_seconds=180,
            title="Direct track",
            artist="load test",
            url=direct.clean_url,
            direct=True,
        )


class SyntheticShortResolver:
    async def resolve(self, short_url: str) -> DirectTrackUrl:
        if short_url != "https://spotify.link/AbC123":
            raise ValueError("unexpected short link")
        return parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")


class SyntheticSoundcloudShortResolver:
    async def resolve(self, short_url: str) -> DirectTrackUrl:
        if short_url != "https://on.soundcloud.com/AbC123":
            raise ValueError("unexpected short link")
        return parse_direct_track_url("https://soundcloud.com/artist/example-track")


def run() -> None:
    settings = Settings()
    configure_logging(settings.bot_token.get_secret_value())
    start_metrics(settings.metrics_port)
    app = MusicBot(settings)
    Gauge("loadtest_db_checked_out", "ingress database connections checked out").set_function(
        cast(AsyncAdaptedQueuePool, app.engine.pool).checkedout
    )
    Gauge("loadtest_redis_in_use", "ingress rate redis connections in use").set_function(
        lambda: len(app.redis.connection_pool._in_use_connections)
    )
    Gauge("loadtest_cache_in_use", "ingress cache connections in use").set_function(
        lambda: len(app.cache_redis.connection_pool._in_use_connections)
    )
    app.bot.session.api = TelegramAPIServer.from_base("http://telegram-stub:8081")
    asyncio.run(app.search.aclose())
    app.search = SearchService(
        [
            SyntheticProvider(Provider.YOUTUBE_MUSIC),
            SyntheticProvider(Provider.ITUNES),
            SyntheticProvider(Provider.BANDCAMP),
        ],
        youtube_fallback=SyntheticProvider(Provider.YOUTUBE),
        timeout_seconds=2,
        gate=app.provider_gate,
        admit=app._admit_provider,
    )
    app.direct = SyntheticDirectResolver(
        None, None, gate=app.provider_gate, admit=app._admit_provider
    )
    app.short_links = cast(SpotifyShortResolver, SyntheticShortResolver())
    app.soundcloud_short_links = cast(SoundcloudShortResolver, SyntheticSoundcloudShortResolver())
    app._register_handlers()
    app.run_webhook()


if __name__ == "__main__":
    run()
