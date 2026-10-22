import asyncio
from time import monotonic
from unittest.mock import AsyncMock

import pytest

from music_bot.catalog.direct import DirectMetadataBusy, DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.providers import BandcampAdapter, YoutubeSearchProvider
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider, Track
from music_bot.runtime.metrics import DIRECT_PROVIDER_REQUESTS, PROVIDER_REQUESTS


@pytest.mark.parametrize("provider", [Provider.BANDCAMP, Provider.YOUTUBE])
async def test_shared_extractor_saturation_is_busy_without_circuit_failure(
    monkeypatch: pytest.MonkeyPatch, provider: Provider
) -> None:
    slots = asyncio.Semaphore(1)
    gate = ProviderGate()
    gate.failed(provider)
    host = "bandcamp" if provider is Provider.BANDCAMP else "youtube"
    adapter = (
        BandcampAdapter(slots) if provider is Provider.BANDCAMP else YoutubeSearchProvider(slots)
    )
    service = SearchService([adapter], gate=gate)
    resolver = DirectResolver(None, None, gate=gate, extractor_slots=slots)
    direct = parse_direct_track_url(
        "https://artist.bandcamp.com/track/song"
        if provider is Provider.BANDCAMP
        else "https://www.youtube.com/watch?v=abcdefghijk"
    )
    spawn = AsyncMock(side_effect=AssertionError("saturated admission must not spawn a process"))
    monkeypatch.setattr("music_bot.runtime.processes.asyncio.create_subprocess_exec", spawn)
    search_busy = PROVIDER_REQUESTS.labels(provider.value, "busy")._value.get()
    direct_busy = DIRECT_PROVIDER_REQUESTS.labels(provider.value, "busy")._value.get()
    try:
        async with slots:
            outcomes = await asyncio.wait_for(
                asyncio.gather(
                    *(service.search("test track", 1) for _ in range(3)), return_exceptions=True
                ),
                timeout=1,
            )
            assert all(isinstance(outcome, SearchBusyError) for outcome in outcomes)
            for _ in range(3):
                with pytest.raises(DirectMetadataBusy):
                    await asyncio.wait_for(resolver.resolve(direct), timeout=1)
            assert gate._failures[host] == 1
            assert gate._open_until[host] <= monotonic()
            assert slots.locked()
            assert not service._running and not resolver._running
            assert PROVIDER_REQUESTS.labels(provider.value, "busy")._value.get() == search_busy + 3
            assert (
                DIRECT_PROVIDER_REQUESTS.labels(provider.value, "busy")._value.get()
                == direct_busy + 3
            )
            spawn.assert_not_called()
        acquired = await gate.acquire(provider, timeout=0.1)
        gate.release(acquired)
    finally:
        await service.aclose()
        await resolver.aclose()


async def test_youtube_fallback_capacity_rejection_preserves_successful_empty_semantics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class EmptyMusic:
        name = Provider.YOUTUBE_MUSIC

        async def asearch(self, query: str, limit: int) -> list[Track]:
            return []

    slots = asyncio.Semaphore(1)
    gate = ProviderGate()
    service = SearchService(
        [EmptyMusic()], youtube_fallback=YoutubeSearchProvider(slots), gate=gate
    )
    spawn = AsyncMock(side_effect=AssertionError("saturated fallback must not spawn"))
    monkeypatch.setattr("music_bot.runtime.processes.asyncio.create_subprocess_exec", spawn)
    try:
        async with slots:
            with pytest.raises(SearchBusyError):
                await asyncio.wait_for(service.search("test track", 1), timeout=1)
            assert gate._failures["youtube"] == 0
            assert gate._open_until["youtube"] == 0
            spawn.assert_not_called()
    finally:
        await service.aclose()
