import asyncio
import json
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import music_bot.runtime.processes as processes
from music_bot.catalog.direct import DirectResolver
from music_bot.catalog.gate import ProviderGate, ProviderUnavailable
from music_bot.catalog.sdk.provider import SDKProvider
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider

_CHILD = """
import json, os, sys, time
config = json.loads(sys.stdin.readline())
print('{"status":"ready"}', flush=True)
for line in sys.stdin:
    request = json.loads(line)
    query = request.get('query', {}).get('text')
    if query == 'partial':
        sys.stdout.write('{"request_id":'); sys.stdout.flush()
        time.sleep(60)
    if query == 'unavailable':
        print(json.dumps({'request_id':request['request_id'],'error':'unavailable'}), flush=True)
        continue
    direct = request.get('direct')
    track = {'provider':config['provider'], 'provider_id':'11dFghVXANMlKmJXsNCbNl',
        'title':str(os.getpid()), 'artist':'offline', 'duration_seconds':180,
        'url':'https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl', 'direct':bool(direct)}
    print(json.dumps({'request_id':request['request_id'],'tracks':[track]}), flush=True)
"""


async def check_partial_cancellation(
    sdk: SDKProvider, search: SearchService, gate: ProviderGate, action: str
) -> None:
    await sdk.warmup()
    process = sdk._process
    assert process is not None and process.stdout is not None
    read_partial, cleanup_entered, allow_cleanup = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    communicate = process.communicate
    original_read = sdk._read

    async def partial_read() -> bytes:
        assert process.stdout is not None
        assert await process.stdout.readexactly(14) == b'{"request_id":'
        if action != "setup_failure":
            read_partial.set()
        return await original_read()

    async def held_cleanup(payload: bytes | None = None) -> tuple[bytes, bytes]:
        cleanup_entered.set()
        await allow_cleanup.wait()
        return await communicate(payload)

    with (
        patch.object(sdk, "_read", partial_read),
        patch.object(process, "communicate", held_cleanup),
    ):
        active = asyncio.create_task(search.search("partial", 1))
        closing: asyncio.Task[object] = active
        try:
            await asyncio.wait_for(read_partial.wait(), timeout=2)
            if action == "shutdown":
                closing = asyncio.create_task(search.aclose())
            else:
                active.cancel()
            await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done() and sdk._lock.locked()
            assert gate._slots["spotify"].locked() and search._running
        finally:
            allow_cleanup.set()
            if not active.done():
                active.cancel()
            await asyncio.gather(closing, active, return_exceptions=True)
        assert active.cancelled()
        assert process.returncode is not None and sdk._process is None
        assert not sdk._lock.locked() and not sdk._calls and not search._running
        assert gate._slots["spotify"]._value == 1


async def run() -> None:
    original_command = processes.python_child

    def command(module: str) -> list[str]:
        return [*original_command(module)[:-2], "-u", "-c", _CHILD]

    processes.python_child = command
    before_fds = len(list(Path("/proc/self/fd").iterdir()))
    baseline_pids = set(Path("/sys/fs/cgroup/cgroup.procs").read_text().split())
    gate = ProviderGate(host_parallelism={"spotify": 1})
    sdk = SDKProvider(Provider.SPOTIFY)
    search = SearchService([sdk], gate=gate, timeout_seconds=0.2)
    direct = DirectResolver(sdk, None, gate=gate)
    completed = asyncio.Event()
    entered = asyncio.Event()
    original_read = sdk._read

    async def held_response() -> bytes:
        response = await original_read()
        entered.set()
        await completed.wait()
        return response

    report: dict[str, object] = {}
    response_patch = patch.object(sdk, "_read", held_response)
    try:
        await sdk.warmup()
        response_patch.start()
        owner = asyncio.create_task(
            direct.resolve(
                parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        started = monotonic()
        results = await asyncio.gather(
            *(search.search("track title", 1) for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(result, SearchBusyError) for result in results)
        assert gate._failures["spotify"] == 0 and gate._open_until["spotify"] == 0
        assert sdk._sequence == 1 and not owner.done()
        report["busy_three_ms"] = round((monotonic() - started) * 1000, 2)
        completed.set()
        assert (await asyncio.wait_for(owner, timeout=2)).direct
        response_patch.stop()
        assert await search.search("track title", 1)

        search._timeout_seconds = 4
        try:
            await check_partial_cancellation(sdk, search, gate, "setup_failure")
        except TimeoutError:
            assert sdk._process is None and not sdk._lock.locked() and not search._running
            assert gate._slots["spotify"]._value == 1
            report["setup_timeout_cleaned"] = True
        else:
            raise AssertionError("missing readiness event was accepted")
        for action in ("cancel", "shutdown"):
            await check_partial_cancellation(sdk, search, gate, action)
            report[f"partial_{action}_reaped"] = True
            if action != "shutdown":
                assert await search.search("track title", 1)

        host = await gate.acquire(Provider.SPOTIFY, timeout=0.1)
        gate.release(host)
        async with SDKProvider(Provider.SPOTIFY) as failing:
            service = SearchService([failing], gate=gate)
            for _ in range(3):
                try:
                    await service.search("unavailable", 1)
                except SearchBusyError:
                    pass
                else:
                    raise AssertionError("sdk failure was accepted")
            try:
                await gate.acquire(Provider.SPOTIFY, timeout=0.1)
            except ProviderUnavailable:
                report["upstream_circuit_opened"] = True
            else:
                raise AssertionError("upstream failures did not open circuit")
    finally:
        completed.set()
        response_patch.stop()
        await direct.aclose()
        await search.aclose()
        processes.python_child = original_command
    after_fds = len(list(Path("/proc/self/fd").iterdir()))
    assert before_fds == after_fds
    assert set(Path("/sys/fs/cgroup/cgroup.procs").read_text().split()) == baseline_pids
    report.update(fd_before=before_fds, fd_after=after_fds, children_remaining=0)
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    asyncio.run(run())
