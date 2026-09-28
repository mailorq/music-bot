import asyncio

import pytest

from music_bot.models import Provider
from music_bot.provider_gate import ProviderGate, ProviderUnavailable


@pytest.mark.asyncio
async def test_youtube_search_and_direct_share_one_host_limit() -> None:
    gate = ProviderGate(parallelism=1)
    host = await gate.acquire(Provider.YOUTUBE_MUSIC, timeout=0.1)
    try:
        with pytest.raises(ProviderUnavailable):
            await gate.acquire(Provider.YOUTUBE, timeout=0.01)
    finally:
        gate.release(host)
    assert await gate.acquire(Provider.YOUTUBE, timeout=0.1) == host
    gate.release(host)


@pytest.mark.asyncio
async def test_provider_circuit_isolated_by_host_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = 100.0
    monkeypatch.setattr("music_bot.provider_gate.monotonic", lambda: clock)
    gate = ProviderGate(failure_threshold=2, cooldown_seconds=30)
    gate.failed(Provider.YOUTUBE_MUSIC)
    gate.failed(Provider.YOUTUBE)
    gate.succeeded(Provider.YOUTUBE_MUSIC)
    with pytest.raises(ProviderUnavailable, match="circuit"):
        await gate.acquire(Provider.YOUTUBE, timeout=0.01)
    host = await gate.acquire(Provider.SOUNDCLOUD, timeout=0.01)
    gate.release(host)
    clock += 31
    host = await gate.acquire(Provider.YOUTUBE, timeout=0.01)
    gate.succeeded(Provider.YOUTUBE)
    gate.release(host)
    host = await gate.acquire(Provider.YOUTUBE_MUSIC, timeout=0.01)
    gate.release(host)


@pytest.mark.asyncio
async def test_waiting_provider_slot_does_not_spawn_unbounded_calls() -> None:
    gate = ProviderGate(parallelism=1)
    host = await gate.acquire(Provider.ITUNES, timeout=0.1)
    try:
        results = await asyncio.gather(
            *(gate.acquire(Provider.ITUNES, timeout=0.01) for _ in range(20)),
            return_exceptions=True,
        )
        assert all(isinstance(result, ProviderUnavailable) for result in results)
    finally:
        gate.release(host)
