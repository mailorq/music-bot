import asyncio
import sys
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid, DirectResolver
from music_bot.catalog.gate import ProviderGate, ProviderUnavailable
from music_bot.catalog.sdk.protocol import SDKLookup, SDKSearch
from music_bot.catalog.sdk.provider import SDKBusy, SDKProvider, SDKUnavailable
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.models import Provider, SearchQuery
from music_bot.runtime.metrics import DIRECT_PROVIDER_REQUESTS, PROVIDER_REQUESTS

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
        service = SearchService([sdk], gate=ProviderGate(parallelism=1))
        tracks = await asyncio.gather(*(service.search("track title", 1) for _ in range(3)))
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


async def test_rich_search_batches_fit_ipc_and_keep_child_usable(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    rich = """
from music_bot.models import CatalogMetadata
def rich_search(self, query, limit):
    metadata = CatalogMetadata(artists=('\\U0001f600'*250,)*20,
                               album_artists=('\\U0001f600'*250,)*20)
    return [Track(provider=self.name, provider_id=str(i), title='Song', artist='Artist',
                  duration_seconds=180, url=self.url, metadata=metadata) for i in range(limit)]
Fake.search = rich_search
worker.run()
"""
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child",
        lambda _: [sys.executable, "-c", _CHILD.replace("worker.run()", rich)],
    )
    async with SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret")) as sdk:
        batch = await sdk.asearch("test track", 10)
        assert 0 < len(batch) < 10
        assert batch[0].metadata is not None and len(batch[0].metadata.artists) == 20
        assert len(await sdk.asearch("test track", 1)) == 1
        assert len(sdk_children[0]) == 1 and sdk._sequence == 2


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


async def test_bypass_admission_does_not_kill_active_request(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = sdk_children
    async with SDKProvider(Provider.YOUTUBE_MUSIC) as sdk:
        assert await sdk.asearch("track title", 1)
        entered = asyncio.Event()
        original_read = sdk._read

        async def read() -> bytes:
            entered.set()
            return await original_read()

        monkeypatch.setattr(sdk, "_read", read)
        active = asyncio.create_task(sdk.asearch("hang", 1))
        await asyncio.wait_for(entered.wait(), timeout=2)
        with pytest.raises(SDKBusy):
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
        gate = ProviderGate(parallelism=1)
        service = SearchService([sdk], gate=gate)
        cleanup_entered, allow_cleanup = asyncio.Event(), asyncio.Event()
        process = processes[0]
        original = process.communicate
        read_entered = asyncio.Event()
        original_read = sdk._read

        async def read() -> bytes:
            read_entered.set()
            return await original_read()

        async def cleanup(input: bytes | None = None) -> tuple[bytes, bytes]:
            cleanup_entered.set()
            await allow_cleanup.wait()
            return await original(input)

        monkeypatch.setattr(process, "communicate", cleanup)
        monkeypatch.setattr(sdk, "_read", read)
        task = asyncio.create_task(service.search("hang", 1))
        await asyncio.wait_for(read_entered.wait(), timeout=2)
        try:
            task.cancel()
            await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and sdk._lock.locked()
            with pytest.raises(ProviderUnavailable):
                await gate.acquire(Provider.YOUTUBE, timeout=0.01)
            assert service._running
        finally:
            allow_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert process.returncode is not None and not sdk._lock.locked()
        assert not service._running and gate._failures["youtube"] == 0
        host = await gate.acquire(Provider.YOUTUBE, timeout=0.05)
        gate.release(host)
        await service.aclose()


@pytest.mark.parametrize("parallelism", [1, 4])
async def test_lookup_contention_does_not_open_circuit(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
    parallelism: int,
) -> None:
    processes, _ = sdk_children
    gate = ProviderGate(parallelism=parallelism)
    gate.failed(Provider.SPOTIFY)
    sdk = SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret"))
    service = SearchService([sdk], gate=gate, timeout_seconds=0.05)
    resolver = DirectResolver(sdk, None, gate=gate)
    entered, finish = asyncio.Event(), asyncio.Event()
    busy = PROVIDER_REQUESTS.labels("spotify", "busy")._value.get()
    try:
        await sdk.warmup()
        original_read = sdk._read

        async def read() -> bytes:
            response = await original_read()
            entered.set()
            await finish.wait()
            return response

        monkeypatch.setattr(sdk, "_read", read)
        owner = asyncio.create_task(
            resolver.resolve(
                parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        results = await asyncio.gather(
            *(service.search("track title", 1) for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(result, SearchBusyError) for result in results)
        assert gate._failures["spotify"] == 1 and gate._open_until["spotify"] == 0
        assert sdk._sequence == 1 and processes[0].returncode is None and not owner.done()
        assert PROVIDER_REQUESTS.labels("spotify", "busy")._value.get() == busy + 3
        finish.set()
        assert (await asyncio.wait_for(owner, timeout=2)).direct
        monkeypatch.setattr(sdk, "_read", original_read)
        assert await service.search("track title", 1)
        assert len(processes) == 1
    finally:
        finish.set()
        await resolver.aclose()
        await service.aclose()


async def test_direct_bypass_contention_is_busy_without_ipc_or_circuit_failure() -> None:
    sdk = SDKProvider(Provider.SPOTIFY, SecretStr("id"), SecretStr("secret"))
    gate = ProviderGate()
    gate.failed(Provider.SPOTIFY)
    resolver = DirectResolver(sdk, None, gate=gate)
    busy = DIRECT_PROVIDER_REQUESTS.labels("spotify", "busy")._value.get()
    try:
        async with sdk._lock:
            for _ in range(3):
                with pytest.raises(DirectMetadataBusy):
                    await resolver.resolve(
                        parse_direct_track_url(
                            "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"
                        )
                    )
            assert sdk._sequence == 0 and sdk._process is None
            assert gate._failures["spotify"] == 1 and gate._open_until["spotify"] == 0
        assert DIRECT_PROVIDER_REQUESTS.labels("spotify", "busy")._value.get() == busy + 3
    finally:
        await resolver.aclose()


async def test_real_sdk_failures_still_open_circuit(
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    gate = ProviderGate(parallelism=1)
    sdk = SDKProvider(Provider.YOUTUBE_MUSIC)
    service = SearchService([sdk], gate=gate)
    try:
        for _ in range(3):
            with pytest.raises(SearchBusyError):
                await service.search("unavailable", 1)
        assert gate._failures["youtube"] == 3
        with pytest.raises(ProviderUnavailable, match="circuit"):
            await gate.acquire(Provider.YOUTUBE, timeout=0.05)
        assert len(sdk_children[0]) == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize("provider", [Provider.SPOTIFY, Provider.SOUNDCLOUD])
async def test_short_link_releases_shared_sdk_host_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
    provider: Any,
) -> None:
    gate = ProviderGate(host_parallelism={"spotify": 1, "soundcloud": 1})
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if provider is Provider.SPOTIFY:
            return httpx.Response(
                200,
                json={
                    "provider_name": "Spotify",
                    "html": '<iframe src="https://open.spotify.com/embed/track/'
                    '11dFghVXANMlKmJXsNCbNl"></iframe>',
                },
            )
        return httpx.Response(302, headers={"Location": "https://soundcloud.com/artist/sample"})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "music_bot.catalog.url_resolver.httpx.AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    sdk = SDKProvider(provider, SecretStr("id"), SecretStr("secret"))
    resolver = DirectResolver(
        sdk if provider is Provider.SPOTIFY else None,
        sdk if provider is Provider.SOUNDCLOUD else None,
        gate=gate,
    )
    short = (
        SpotifyShortResolver(gate=gate)
        if provider is Provider.SPOTIFY
        else SoundcloudShortResolver(gate=gate)
    )
    url = (
        "https://spotify.link/AbC123"
        if provider is Provider.SPOTIFY
        else "https://on.soundcloud.com/AbC123"
    )
    try:
        host = await gate.acquire(provider, timeout=0.1)
        try:
            with pytest.raises(DirectMetadataBusy):
                await short.resolve(url)
            assert calls == 0 and gate._failures[host] == 0
        finally:
            gate.release(host)
        direct = await short.resolve(url)
        assert (await asyncio.wait_for(resolver.resolve(direct), timeout=3)).direct
        assert calls == 1 and gate._slots[host]._value == 1
    finally:
        await resolver.aclose()


async def test_cancelled_gate_waiter_does_not_change_circuit_or_owned_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = ProviderGate(parallelism=1)
    sdk = SDKProvider(Provider.SPOTIFY)
    service = SearchService([sdk], gate=gate)
    host = await gate.acquire(Provider.SPOTIFY, timeout=0.1)
    entered = asyncio.Event()
    original = gate.acquire

    async def acquire(provider: Provider, timeout: float) -> str:
        entered.set()
        return await original(provider, timeout)

    monkeypatch.setattr(gate, "acquire", acquire)
    request = asyncio.create_task(service.search("track title", 1))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert gate._failures[host] == 0 and gate._slots[host].locked()
        assert sdk._process is None and sdk._sequence == 0
    finally:
        gate.release(host)
        await service.aclose()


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


@pytest.mark.parametrize("status", [400, 404, 429, 500])
async def test_spotify_lookup_preserves_rejection_classification_through_ipc(
    monkeypatch: pytest.MonkeyPatch,
    sdk_children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
    status: int,
) -> None:
    code = """
import music_bot.catalog.sdk.worker as worker
from spotipy.exceptions import SpotifyException
original = worker.SpotifyProvider
def create(*args):
    provider = original(*args)
    def track(identity):
        if identity != '11dFghVXANMlKmJXsNCbNl':
            raise SpotifyException(HTTP_STATUS, -1, 'offline provider error')
        return {'id': identity, 'name': 'song', 'artists': [{'name': 'artist'}],
                'album': {'images': []}, 'duration_ms': 180000,
                'external_urls': {'spotify': 'https://open.spotify.com/track/' + identity}}
    provider._client.track = track
    return provider
worker.SpotifyProvider = create
worker.run()
"""
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child",
        lambda _: [sys.executable, "-c", code.replace("HTTP_STATUS", str(status))],
    )
    gate = ProviderGate(host_parallelism={"spotify": 1})
    sdk = SDKProvider(Provider.SPOTIFY, SecretStr("offline-id"), SecretStr("offline-secret"))
    resolver = DirectResolver(sdk, None, gate=gate)
    try:
        for index in range(3):
            with pytest.raises(
                DirectMetadataInvalid if status in {400, 404} else DirectMetadataBusy
            ):
                await resolver.resolve(
                    parse_direct_track_url(f"https://open.spotify.com/track/{index:022d}")
                )
        assert gate._failures["spotify"] == (0 if status in {400, 404} else 3)
        assert len(sdk_children[0]) == 1 and sdk._sequence == 3
        if status in {400, 404}:
            assert gate._open_until["spotify"] == 0
            track = await resolver.resolve(
                parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
            )
            assert track.direct and track.provider_id == "11dFghVXANMlKmJXsNCbNl"
            assert sdk._sequence == 4 and len(sdk_children[0]) == 1
        else:
            with pytest.raises(ProviderUnavailable, match="circuit"):
                await gate.acquire(Provider.SPOTIFY, timeout=0.05)
    finally:
        await resolver.aclose()
