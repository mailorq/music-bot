import asyncio
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from music_bot.catalog.direct import DirectMetadataBusy, DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.providers import YoutubeSearchProvider, iTunesSearchAdapter
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider
from music_bot.runtime.processes import ProcessBusy, run_python


@pytest.fixture
async def children(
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
        "music_bot.runtime.processes.python_child",
        lambda module: [
            sys.executable,
            "-c",
            "import sys,time; sys.stdin.buffer.read(); print('ready',flush=True); time.sleep(60)",
        ],
    )
    try:
        yield processes, started
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.communicate()


@pytest.mark.parametrize("action", ["timeout", "cancel", "shutdown"])
async def test_search_reaps_child_before_releasing_provider_slot(
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event], action: str
) -> None:
    processes, started = children
    gate = ProviderGate(parallelism=1)
    service = SearchService([YoutubeSearchProvider()], timeout_seconds=0.25, gate=gate)
    request = asyncio.create_task(service.search("track title", 1))
    await asyncio.wait_for(started.wait(), timeout=2)
    if action == "cancel":
        request.cancel()
    elif action == "shutdown":
        await service.aclose()
    expected = SearchBusyError if action == "timeout" else asyncio.CancelledError
    with pytest.raises(expected):
        await asyncio.wait_for(request, timeout=2)
    assert processes and all(process.returncode is not None for process in processes)
    assert not service._running
    assert gate._failures["youtube"] == (1 if action == "timeout" else 0)
    host = await gate.acquire(Provider.YOUTUBE, timeout=0.05)
    gate.release(host)
    if action == "shutdown":
        with pytest.raises(SearchBusyError, match="shutting down"):
            await service.search("another title", 1)


@pytest.mark.parametrize("action", ["cancel", "shutdown"])
async def test_direct_cancellation_reaps_child_and_returns_slots(
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event], action: str
) -> None:
    processes, started = children
    gate = ProviderGate(parallelism=1)
    resolver = DirectResolver(None, None, parallelism=1, gate=gate)
    direct = parse_direct_track_url("https://music.youtube.com/watch?v=dQw4w9WgXcQ")
    request = asyncio.create_task(resolver.resolve(direct))
    await asyncio.wait_for(started.wait(), timeout=2)
    if action == "cancel":
        request.cancel()
    else:
        await resolver.aclose()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, timeout=2)
    assert processes and all(process.returncode is not None for process in processes)
    assert not resolver._running
    assert not resolver._slots.locked()
    host = await gate.acquire(direct.provider, timeout=0.05)
    gate.release(host)
    if action == "shutdown":
        with pytest.raises(DirectMetadataBusy, match="shutting down"):
            await resolver.resolve(direct)


@pytest.mark.parametrize("code", ["print('x'*262144)", "raise SystemExit(7)"])
async def test_child_output_and_exit_failures_reap_process(
    monkeypatch: pytest.MonkeyPatch,
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
    code: str,
) -> None:
    processes, _ = children
    monkeypatch.setattr(
        "music_bot.runtime.processes.python_child", lambda module: [sys.executable, "-c", code]
    )
    expected = ValueError if "print" in code else subprocess.CalledProcessError
    with pytest.raises(expected):
        await asyncio.wait_for(run_python("test", b"", timeout=2), timeout=3)
    assert processes and all(process.returncode is not None for process in processes)


async def test_repeated_cancellation_waits_for_child_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, started = children
    cleanup_entered = asyncio.Event()
    allow_cleanup = asyncio.Event()
    task = asyncio.create_task(run_python("test", b"", timeout=5))
    await asyncio.wait_for(started.wait(), timeout=2)
    process = processes[0]
    original = process.communicate

    async def cleanup(input: bytes | None = None) -> tuple[bytes, bytes]:
        cleanup_entered.set()
        await allow_cleanup.wait()
        return await original(input)

    monkeypatch.setattr(process, "communicate", cleanup)
    try:
        task.cancel()
        await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    assert process.returncode is not None


async def test_shared_extractor_capacity_bounds_children_and_waiting_deadline(
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, _ = children
    slots = asyncio.Semaphore(2)
    tasks = [asyncio.create_task(run_python("test", b"", timeout=5, slots=slots)) for _ in range(2)]
    try:
        async with asyncio.timeout(2):
            while len(processes) != 2:
                await asyncio.sleep(0.01)
        with pytest.raises(ProcessBusy):
            await run_python("test", b"", timeout=0.05, slots=slots)
        assert len(processes) == 2 and slots.locked()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert all(process.returncode is not None for process in processes)
    async with asyncio.timeout(0.1), slots:
        pass


async def test_running_direct_extractor_does_not_open_another_provider_circuit(
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, started = children
    slots = asyncio.Semaphore(1)
    gate = ProviderGate()
    gate.failed(Provider.YOUTUBE)
    service = SearchService([YoutubeSearchProvider(slots)], gate=gate)
    resolver = DirectResolver(None, None, gate=gate, extractor_slots=slots)
    owner = asyncio.create_task(
        resolver.resolve(parse_direct_track_url("https://artist.bandcamp.com/track/song"))
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                *(service.search("test track", 1) for _ in range(3)), return_exceptions=True
            ),
            timeout=1,
        )
        assert all(isinstance(outcome, SearchBusyError) for outcome in outcomes)
        assert len(processes) == 1 and not owner.done() and slots.locked()
        assert gate._failures["youtube"] == 1 and gate._open_until["youtube"] == 0
        assert gate._failures["bandcamp"] == 0
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        await service.aclose()
        await resolver.aclose()
    assert owner.cancelled() and processes[0].returncode is not None
    assert not slots.locked() and not resolver._running


async def test_direct_sdk_cancellation_reaps_child_before_releasing_slot(
    children: tuple[list[asyncio.subprocess.Process], asyncio.Event],
) -> None:
    processes, started = children
    direct = parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")

    sdk = SDKProvider(Provider.SPOTIFY)
    resolver = DirectResolver(sdk, None, parallelism=1)
    request = asyncio.create_task(resolver.resolve(direct))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert processes and all(process.returncode is not None for process in processes)
        assert not resolver._running
        assert not resolver._slots.locked()
    finally:
        await resolver.aclose()
    assert not resolver._running


@pytest.mark.parametrize("mode", ["hung", "oversized", "invalid_json"])
async def test_itunes_failure_closes_stream(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    closed = False

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if mode == "hung":
                await asyncio.Event().wait()
            yield b"x" * 65537 if mode == "oversized" else b"{invalid"

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "music_bot.catalog.providers.httpx.AsyncClient",
        lambda **kwargs: original(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Stream())),
            **kwargs,
        ),
    )
    expected = TimeoutError if mode == "hung" else ValueError
    with pytest.raises(expected):
        await asyncio.wait_for(iTunesSearchAdapter().asearch("track title", 1), timeout=4)
    assert closed
