import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import median
from time import monotonic

from pydantic import SecretStr

import music_bot.runtime.processes as processes
from music_bot.bot.main import MusicBot
from music_bot.catalog.sdk.protocol import SDKSearch
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.config import Settings
from music_bot.models import Provider, SearchQuery

_CHILD = """
import os, time
import music_bot.catalog.sdk.worker as worker
from music_bot.models import Provider, Track
auth_calls = 0
def token(self):
    global auth_calls
    auth_calls += 1
    return {'access_token':'offline-token','token_type':'Bearer','expires_in':3600}
original_spotify = worker.SpotifyProvider.__init__
def spotify_init(self, *args):
    from spotipy.oauth2 import SpotifyClientCredentials
    SpotifyClientCredentials._request_access_token = token
    original_spotify(self, *args)
worker.SpotifyProvider.__init__ = spotify_init
def search(self, query, limit):
    if query == 'hang':
        time.sleep(60)
    if self.name is Provider.SPOTIFY:
        self._credentials.get_access_token(as_dict=False)
    if self.name is Provider.SOUNDCLOUD:
        from contextlib import closing
        from soundcloud import SoundCloud
        with closing(SoundCloud(client_id='offline-id')._session):
            pass
    time.sleep(.01)
    urls = {
        Provider.YOUTUBE_MUSIC:'https://music.youtube.com/watch?v=abcdefghijk',
        Provider.SPOTIFY:'https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl',
        Provider.SOUNDCLOUD:'https://soundcloud.com/artist/sample',
    }
    return [Track(provider=self.name, provider_id='sample', title=str(os.getpid()),
        artist=str(auth_calls), duration_seconds=180, url=urls[self.name])]
worker.YoutubeMusicProvider.search = search
worker.SpotifyProvider.search = search
worker.SoundcloudProvider.search = search
worker.run()
"""


def cgroup(name: str) -> int:
    return int(Path(f"/sys/fs/cgroup/{name}").read_text())


async def run() -> None:
    original = processes.python_child

    def command(module: str) -> list[str]:
        if module == "music_bot.catalog.sdk.worker":
            return [*original(module)[:-2], "-c", _CHILD]
        if module == "sdk-probe-extractor":
            return [
                *original(module)[:-2],
                "-c",
                "import time; "
                "from music_bot.catalog import bandcamp_search, direct_extract, youtube_search; "
                "from yt_dlp import YoutubeDL; "
                "ydl=YoutubeDL({'quiet':True,'cachedir':False,'noplaylist':True}); "
                "ydl.get_info_extractor('Youtube'); ydl.get_info_extractor('Bandcamp'); "
                "print('ready',flush=True); time.sleep(60)",
            ]
        return original(module)

    processes.python_child = command
    app = MusicBot(
        Settings(
            _env_file=None,
            bot_token=SecretStr("123456:testtoken"),
            spotify_client_id=SecretStr("offline-id"),
            spotify_client_secret=SecretStr("offline-secret"),
            soundcloud_client_id=SecretStr("offline-id"),
        )
    )
    providers = [
        provider for provider in app.search._providers if isinstance(provider, SDKProvider)
    ]
    spotify_index = next(
        index for index, provider in enumerate(providers) if provider.name is Provider.SPOTIFY
    )
    fd_before = len(list(Path("/proc/self/fd").iterdir()))
    started = monotonic()
    try:
        await app._warm_providers()
        startup_ms = (monotonic() - started) * 1000
        assert all(provider._process is not None for provider in providers)
        started = monotonic()
        cold = await asyncio.gather(*(provider.asearch("track title", 1) for provider in providers))
        cold_ms = (monotonic() - started) * 1000
        assert len(providers) == 3 and len({batch[0].title for batch in cold}) == 3
        warmed_bytes = cgroup("memory.current")
        samples: list[float] = []
        for _ in range(20):
            started = monotonic()
            warm = await asyncio.gather(
                *(provider.asearch("track title", 1) for provider in providers)
            )
            samples.append((monotonic() - started) * 1000)
            assert [batch[0].title for batch in warm] == [batch[0].title for batch in cold]
            assert warm[spotify_index][0].artist == "1"
        youtube = providers[0]
        started = monotonic()
        try:
            await youtube._call(SDKSearch(query=SearchQuery(text="hang"), limit=1), 0.2)
        except TimeoutError:
            pass
        else:
            raise AssertionError("stuck sdk did not time out")
        timeout_ms = (monotonic() - started) * 1000
        assert youtube._process is None and not youtube._lock.locked()
        recovered = await youtube.asearch("track title", 1)
        assert recovered[0].title != cold[0][0].title
        transient_samples = []
        async with AsyncExitStack() as stack:
            for count in range(1, processes.METADATA_PROCESS_PARALLELISM + 1):
                process = await stack.enter_async_context(
                    processes.python_process("sdk-probe-extractor")
                )
                assert process.stdout is not None
                assert await asyncio.wait_for(process.stdout.readline(), 5) == b"ready\n"
                memory = cgroup("memory.current")
                transient_samples.append({"extractors": count, "memory_bytes": memory})
        peak_bytes = cgroup("memory.peak")
        report: dict[str, object] = {
            "scope": "offline metadata; actual sdk imports, sessions and token cache",
            "startup_three_ms": round(startup_ms, 2),
            "first_three_ms": round(cold_ms, 2),
            "warm_three_p50_ms": round(median(samples), 2),
            "warm_three_p95_ms": round(sorted(samples)[18], 2),
            "hung_timeout_ms": round(timeout_ms, 2),
            "warmed_memory_bytes": warmed_bytes,
            "extractor_memory": transient_samples,
            "memory_peak_bytes": peak_bytes,
            "memory_limit_bytes": cgroup("memory.max"),
            "spotify_auth_requests": 1,
            "startup_deadline_seconds": 10,
            "search_deadline_seconds": 4,
        }
    finally:
        await app._close_resources()
        await app.bot.session.close()
        processes.python_child = original
    fd_after = len(list(Path("/proc/self/fd").iterdir()))
    assert fd_after == fd_before
    report.update(fd_before=fd_before, fd_after=fd_after)
    print(json.dumps(report), flush=True)
    assert peak_bytes < cgroup("memory.max") * 0.9


if __name__ == "__main__":
    asyncio.run(run())
