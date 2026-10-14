import asyncio
import sys
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any

import pytest
from pydantic import SecretStr

from music_bot.catalog.direct import DirectMetadataBusy, DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.sdk.protocol import SDKLookup, SDKSearch
from music_bot.catalog.sdk.provider import SDKProvider, SDKUnavailable
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider, SearchQuery

_CHILD = """
import os, sys, time
import music_bot.catalog.sdk.worker as worker
from music_bot.models import Track, Provider
class Fake:
    def __init__(self, *args):
        self.calls = 0
    def search(self, query, limit):
        self.calls += 1
        if query == 'hang':
            time.sleep(60)
        if query == 'exit':
            os._exit(7)
        if query == 'invalid json':
            sys.__stdout__.write('{invalid\\n'); sys.__stdout__.flush(); time.sleep(60)
        if query == 'oversized':
            sys.__stdout__.write('x'*131072); sys.__stdout__.flush(); time.sleep(60)
        if query == 'stale':
            sys.__stdout__.write('{"request_id":0,"tracks":[]}\\n')
            sys.__stdout__.flush(); time.sleep(60)
        if query == 'invalid':
            raise ValueError('secret must not leave child')
        if query == 'unavailable':
            raise OSError('secret must not leave child')
        time.sleep(.01)
        print('untrusted sdk debug output')
        return [Track(provider=self.name, provider_id='sample', title=str(os.getpid()),
            artist=str(self.calls), duration_seconds=180, url=self.url)]
    def lookup(self, direct):
        self.calls += 1
        if direct.track_id == '0000000000000000000000':
            os._exit(7)
        if direct.track_id == 'hang':
            time.sleep(60)
        return Track(provider=self.name, provider_id=direct.track_id,
            title=str(os.getpid()), artist=str(self.calls), duration_seconds=180,
            url=direct.clean_url, direct=True)
    def close(self):
        pass
class YT(Fake):
    name = Provider.YOUTUBE_MUSIC
    url = 'https://music.youtube.com/watch?v=abcdefghijk'
class Spotify(Fake):
    name = Provider.SPOTIFY
    url = 'https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl'
class Soundcloud(Fake):
    name = Provider.SOUNDCLOUD
    url = 'https://soundcloud.com/artist/sample'
worker.YoutubeMusicProvider = YT
worker.SpotifyProvider = Spotify
worker.SoundcloudProvider = Soundcloud
worker.run()
"""


@pytest.fixture
async def sdk_children(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[list[asyncio.subprocess.Process], asyncio.Event]]:
    processes: list[asyncio.subprocess.Process] = []
    started = asyncio.Event()
    original = asyncio.create_subprocess_exec

    async def create(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr("music_bot.runtime.processes.asyncio.create_subprocess_exec", create)
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child", lambda _: [sys.executable, "-c", _CHILD]
    )
    try:
        yield processes, started
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.communicate()


@pytest.mark.parametrize(
    "provider", [Provider.YOUTUBE_MUSIC, Provider.SPOTIFY, Provider.SOUNDCLOUD]
)
async def test_persistent_child_reuses_client_and_serializes_calls(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event], provider: Any
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(provider, SecretStr("test-id"), SecretStr("test-secret")) as sdk:
        tracks = await asyncio.gather(*(sdk.asearch("track title", 1) for _ in range(3)))
        assert [batch[0].artist for batch in tracks] == ["1", "2", "3"]
        assert len({batch[0].title for batch in tracks}) == 1
        assert len(processes) == 1 and sdk._process is processes[0]
    assert processes[0].returncode is not None


async def test_search_and_lookup_share_spotify_client(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret")) as sdk:
        search = SearchService([sdk])
        direct = DirectResolver(sdk, None)
        batch = await search.search("track title", 1)
        track = await direct.resolve(
            parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
        )
        assert batch[0].title == track.title
        assert track.artist == "2" and track.direct
        await direct.aclose()
        await search.aclose()
        assert processes[0].returncode is not None


@pytest.mark.parametrize("action", ["timeout", "cancel", "shutdown"])
async def test_stuck_sdk_is_reaped_before_capacity_is_released(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event], action: str
) -> None:
    processes, started = sdk_children
    sdk = SDKProvider(Provider.YOUTUBE_MUSIC)
    gate = ProviderGate(parallelism=1)
    service = SearchService([sdk], timeout_seconds=1, gate=gate)
    request = asyncio.create_task(service.search("hang", 1))
    await asyncio.wait_for(started.wait(), timeout=2)
    if action == "cancel":
        request.cancel()
    elif action == "shutdown":
        await service.aclose()
    expected = SearchBusyError if action == "timeout" else asyncio.CancelledError
    with pytest.raises(expected):
        await asyncio.wait_for(request, timeout=3)
    assert processes[0].returncode is not None
    assert not service._running and not sdk._lock.locked()
    host = await gate.acquire(Provider.YOUTUBE_MUSIC, timeout=0.05)
    gate.release(host)
    if action != "shutdown":
        await sdk.warmup()
        assert await service.search("track title", 1)
        assert len(processes) == 2
    await service.aclose()


@pytest.mark.parametrize("query", ["exit", "invalid json", "oversized", "stale"])
async def test_broken_protocol_discards_child_and_recovers(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event], query: str
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        with pytest.raises(SDKUnavailable):
            await sdk.asearch(query, 1)
        assert processes[0].returncode is not None
        assert await sdk.asearch("track title", 1)
        assert len(processes) == 2


async def test_clean_operational_errors_preserve_child_and_hide_details(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        for query, error in (("invalid", ValueError), ("unavailable", SDKUnavailable)):
            with pytest.raises(error) as caught:
                await sdk.asearch(query, 1)
            assert "secret" not in str(caught.value)
        assert (await sdk.asearch("track title", 1))[0].artist == "3"
        assert len(processes) == 1


async def test_one_provider_stall_does_not_block_another(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    async with (
        SDKProvider(Provider.YOUTUBE_MUSIC) as youtube,
        SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret")) as spotify,
    ):
        hung = asyncio.create_task(youtube.asearch("hang", 1))
        started = monotonic()
        assert await spotify.asearch("track title", 1)
        assert monotonic() - started < 3
        hung.cancel()
        with pytest.raises(asyncio.CancelledError):
            await hung


async def test_lookup_shutdown_stops_hung_sdk_and_rejects_new_calls(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    sdk = SDKProvider(Provider.SOUNDCLOUD, SecretStr("id"))
    resolver = DirectResolver(None, sdk)
    request = asyncio.create_task(
        resolver.resolve(parse_direct_track_url("https://soundcloud.com/artist/hang"))
    )
    while sdk._process is None:
        await asyncio.sleep(0.01)
    await resolver.aclose()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert processes[0].returncode is not None
    assert not resolver._running and not resolver._slots.locked()
    with pytest.raises(DirectMetadataBusy):
        await resolver.resolve(parse_direct_track_url("https://soundcloud.com/artist/sample"))


async def test_waiter_timeout_does_not_kill_active_request(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        assert await sdk.asearch("track title", 1)
        active = asyncio.create_task(sdk.asearch("hang", 1))
        await asyncio.sleep(0.05)
        with pytest.raises(TimeoutError):
            await sdk._call(SDKSearch(query=SearchQuery(text="track title"), limit=1), 0.05)
        assert processes[0].returncode is None
        assert not active.done()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active


async def test_repeated_sdk_cancellation_waits_for_reap(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        assert await sdk.asearch("track title", 1)
        cleanup_entered, allow_cleanup = asyncio.Event(), asyncio.Event()
        process = processes[0]
        original = process.communicate

        async def cleanup(input: bytes | None = None) -> tuple[bytes, bytes]:
            cleanup_entered.set()
            await allow_cleanup.wait()
            return await original(input)

        monkeypatch.setattr(process, "communicate", cleanup)
        task = asyncio.create_task(sdk.asearch("hang", 1))
        await asyncio.sleep(0.05)
        try:
            task.cancel()
            await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and sdk._lock.locked()
        finally:
            allow_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert process.returncode is not None and not sdk._lock.locked()


def test_lookup_boundary_rejects_internal_urls() -> None:
    with pytest.raises(ValueError):
        SDKLookup.model_validate_json(
            '{"direct":{"provider":"soundcloud","track_id":"sample",'
            '"clean_url":"https://127.0.0.1/artist/sample"}}'
        )


async def test_prewarm_preserves_short_request_deadline_without_searching(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child",
        lambda _: [
            sys.executable,
            "-c",
            _CHILD.replace("self.calls = 0", "time.sleep(.25); self.calls = 0"),
        ],
    )
    async with SDKProvider(Provider.YOUTUBE_MUSIC, search_timeout=0.1) as sdk:
        await sdk.warmup()
        assert (await sdk.asearch("track title", 1))[0].artist == "1"


async def test_failed_warmup_reaps_child_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    monkeypatch.setattr("music_bot.catalog.sdk.provider.SDK_STARTUP_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child",
        lambda _: [
            sys.executable,
            "-c",
            _CHILD.replace("self.calls = 0", "time.sleep(60); self.calls = 0"),
        ],
    )
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        with pytest.raises(TimeoutError):
            await sdk.warmup()
        assert processes[0].returncode is not None and sdk._process is None
        monkeypatch.setattr("music_bot.catalog.sdk.provider.SDK_STARTUP_TIMEOUT_SECONDS", 10)
        monkeypatch.setattr(
            "music_bot.runtime.processes.python_child", lambda _: [sys.executable, "-c", _CHILD]
        )
        await sdk.warmup()
        assert await sdk.asearch("track title", 1)


async def test_empty_readiness_frame_is_rejected_and_child_reaped(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    code = "import sys,time; print('{}',flush=True); time.sleep(60)"
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child", lambda _: [sys.executable, "-c", code]
    )
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        with pytest.raises(SDKUnavailable):
            await sdk.warmup()
        assert processes[0].returncode is not None and sdk._process is None


async def test_direct_lookup_crash_counts_as_provider_failure(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    gate = ProviderGate()
    gate.failed(Provider.SPOTIFY)
    sdk = SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret"))
    resolver = DirectResolver(sdk, None, gate=gate)
    try:
        with pytest.raises(DirectMetadataBusy):
            await resolver.resolve(
                parse_direct_track_url("https://open.spotify.com/track/0000000000000000000000")
            )
        assert gate._failures["spotify"] == 2
        assert sdk_children[0][0].returncode is not None
    finally:
        await resolver.aclose()
