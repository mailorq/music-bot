import pytest

from loadtest.fixtures.harness import SyntheticDirectResolver, SyntheticProvider
from music_bot.catalog.direct import DirectMetadataBusy
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider


async def test_fixture_search_and_direct_lookup_share_provider_quota() -> None:
    remaining = 1
    calls: list[Provider] = []

    async def admit(provider: Provider) -> bool:
        nonlocal remaining
        calls.append(provider)
        remaining -= 1
        return remaining >= 0

    gate = ProviderGate()
    search = SearchService([SyntheticProvider(Provider.ITUNES)], gate=gate, admit=admit)
    resolver = SyntheticDirectResolver(None, None, gate=gate, admit=admit)
    try:
        assert await search.search("itunes sample", 1)
        with pytest.raises(DirectMetadataBusy, match="quota"):
            await resolver.resolve(parse_direct_track_url("https://music.apple.com/us/song/987654"))
        with pytest.raises(SearchBusyError):
            await search.search("itunes sample", 1)
        assert calls == [Provider.ITUNES] * 3
        assert gate._slots["itunes"]._value == 4
        assert gate._failures["itunes"] == 0
    finally:
        await resolver.aclose()
        await search.aclose()
