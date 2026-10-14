import asyncio
from collections.abc import Sequence
from types import SimpleNamespace

import orjson
import pytest
from pydantic import ValidationError

from music_bot.catalog.providers import (
    SoundcloudProvider,
    SpotifyProvider,
    YoutubeMusicProvider,
    _SpotifyTrack,
    _YtSong,
)
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.models import Provider, SearchQuery, Track


@pytest.mark.parametrize(
    "text",
    [
        "",
        "a",
        "x" * 101,
        "https://example.com",
        "song.example",
        "hello 😀",
        "1\u20e3",
        "\u2139\u2139",
        "\u24c2\u24c2",
        "\u2122\u2122",
        "song\nname",
    ],
)
def test_query_rejects_unsupported_input(text: str) -> None:
    with pytest.raises(ValidationError):
        SearchQuery(text=text)


def test_query_accepts_song_title_and_normalizes_spaces() -> None:
    assert SearchQuery(text="  AC DC   Back in Black  ").text == "AC DC Back in Black"
    assert SearchQuery(text="Mr. Brightside").text == "Mr. Brightside"


def test_track_rejects_wrong_provider_host() -> None:
    with pytest.raises(ValidationError):
        Track(
            provider=Provider.SPOTIFY,
            provider_id="abc",
            duration_seconds=259,
            title="title",
            artist="artist",
            url="https://example.com/track/abc",
        )


def test_track_discards_untrusted_artwork_url() -> None:
    track = Track(
        provider=Provider.SPOTIFY,
        provider_id="abc",
        duration_seconds=259,
        title="title",
        artist="artist",
        url="https://open.spotify.com/track/abc",
        artwork_url="https://example.com/art.jpg",
    )

    assert track.artwork_url is None


def test_track_rejects_coerced_duration_and_unknown_fields() -> None:
    payload = {
        "provider": Provider.SPOTIFY,
        "provider_id": "abc",
        "title": "title",
        "artist": "artist",
        "url": "https://open.spotify.com/track/abc",
        "duration_seconds": 259,
    }
    with pytest.raises(ValidationError):
        Track.model_validate({**payload, "duration_seconds": True})
    with pytest.raises(ValidationError):
        Track.model_validate({**payload, "admin": True})
    with pytest.raises(ValidationError):
        Track.model_validate({**payload, "duration_seconds": 10**20})
    with pytest.raises(ValidationError):
        Track.model_validate({**payload, "duration_seconds": 1201})
    valid = Track.model_validate({**payload, "duration_seconds": 1200})
    serialized = orjson.loads(orjson.dumps(valid.model_dump(mode="json")))
    assert serialized["duration_seconds"] == 1200


def test_youtube_provider_parses_song() -> None:
    class Client:
        def search(self, query: str, filter: str, limit: int) -> list[dict[str, object]]:
            assert (query, filter, limit) == ("oasis wonderwall", "songs", 2)
            return [
                {
                    "videoId": "invalid",
                    "title": "Long metadata",
                    "artists": [{"name": "Oasis"}],
                    "duration_seconds": 10**20,
                },
                {
                    "videoId": "ZrOKjDZOtkA",
                    "title": "Wonderwall",
                    "artists": [{"name": "Oasis"}],
                    "duration_seconds": 259,
                    "thumbnails": [{"url": "https://example.com/art.jpg"}],
                },
            ]

    provider = YoutubeMusicProvider.__new__(YoutubeMusicProvider)
    provider._client = Client()

    tracks = provider.search("oasis wonderwall", 2)

    assert len(tracks) == 1
    assert tracks[0].provider_id == "ZrOKjDZOtkA"
    assert tracks[0].duration_seconds == 259


def test_spotify_provider_parses_track() -> None:
    class Client:
        def search(self, q: str, type: str, limit: int) -> dict[str, object]:
            assert (q, type, limit) == ("oasis wonderwall", "track", 2)
            return {
                "tracks": {
                    "items": [
                        {
                            "id": "11dFghVXANMlKmJXsNCbNl",
                            "name": "Wonderwall",
                            "artists": [{"name": "Oasis"}],
                            "album": {"images": []},
                            "external_urls": {
                                "spotify": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"
                            },
                            "duration_ms": 259000,
                        }
                    ]
                }
            }

    provider = SpotifyProvider.__new__(SpotifyProvider)
    provider._client = Client()

    tracks = provider.search("oasis wonderwall", 2)

    assert len(tracks) == 1
    assert tracks[0].provider is Provider.SPOTIFY
    assert tracks[0].duration_seconds == 259


def test_soundcloud_provider_skips_incomplete_item(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = False

    class Session:
        timeout = 0

        def close(self) -> None:
            nonlocal closed
            closed = True

    class Client:
        _session = Session()

        def search_tracks(self, query: str, limit: int) -> list[SimpleNamespace]:
            assert (query, limit) == ("oasis wonderwall", 3)
            return [
                SimpleNamespace(user=SimpleNamespace(username="Oasis")),
                SimpleNamespace(duration=259000, user=None),
                SimpleNamespace(
                    duration=259000,
                    urn="soundcloud:tracks:sample",
                    title="Wonderwall",
                    user=SimpleNamespace(username="Oasis"),
                    permalink_url="https://soundcloud.com/oasis/wonderwall",
                    artwork_url=None,
                ),
            ]

    monkeypatch.setattr("soundcloud.SoundCloud", lambda client_id: Client())
    provider = SoundcloudProvider("test")

    tracks = provider.search("oasis wonderwall", 3)

    assert len(tracks) == 1
    assert tracks[0].title == "Wonderwall"
    assert closed


def test_provider_payloads_reject_boolean_durations() -> None:
    with pytest.raises(ValidationError):
        _YtSong.model_validate(
            {
                "videoId": "sample",
                "title": "title",
                "artists": [{"name": "artist"}],
                "duration_seconds": True,
            }
        )
    with pytest.raises(ValidationError):
        _SpotifyTrack.model_validate(
            {
                "id": "sample",
                "name": "title",
                "artists": [{"name": "artist"}],
                "album": {"images": []},
                "external_urls": {"spotify": "https://open.spotify.com/track/sample"},
                "duration_ms": True,
            }
        )


@pytest.mark.asyncio
async def test_search_merges_and_ranks_provider_results() -> None:
    class ProviderStub:
        def __init__(self, name: Provider, tracks: Sequence[Track]) -> None:
            self.name = name
            self._tracks = tracks

        async def asearch(self, query: str, limit: int) -> list[Track]:
            return list(self._tracks[:limit])

    exact = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="exact",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=ZrOKjDZOtkA",
    )
    other = Track(
        provider=Provider.SPOTIFY,
        provider_id="other",
        duration_seconds=259,
        title="Different Song",
        artist="Someone",
        url="https://open.spotify.com/track/other",
    )
    service = SearchService(
        [
            ProviderStub(Provider.YOUTUBE_MUSIC, [exact, exact]),
            ProviderStub(Provider.SPOTIFY, [other]),
        ]
    )

    results = await service.search("Wonderwall Oasis", limit=5)

    assert results == [exact, other]


@pytest.mark.asyncio
async def test_burst_waits_for_provider_slots_instead_of_returning_empty() -> None:
    track = Track(
        provider=Provider.YOUTUBE_MUSIC,
        provider_id="sample",
        duration_seconds=259,
        title="Wonderwall",
        artist="Oasis",
        url="https://music.youtube.com/watch?v=sample",
    )

    class SlowProvider:
        name = Provider.YOUTUBE_MUSIC

        async def asearch(self, query: str, limit: int) -> list[Track]:
            await asyncio.sleep(0.05)
            return [track]

    service = SearchService([SlowProvider()], timeout_seconds=1, provider_parallelism=2)
    results = await asyncio.gather(*(service.search("Wonderwall", 1) for _ in range(12)))

    assert results == [[track]] * 12


@pytest.mark.asyncio
async def test_all_failed_providers_raise_busy() -> None:
    class FailedProvider:
        name = Provider.YOUTUBE_MUSIC

        async def asearch(self, query: str, limit: int) -> list[Track]:
            raise TimeoutError

    with pytest.raises(SearchBusyError):
        await SearchService([FailedProvider()]).search("Wonderwall", 1)


@pytest.mark.asyncio
async def test_empty_partial_failure_is_not_reported_as_complete() -> None:
    class EmptyProvider:
        name = Provider.ITUNES

        async def asearch(self, query: str, limit: int) -> list[Track]:
            return []

    class FailedProvider:
        name = Provider.YOUTUBE_MUSIC

        async def asearch(self, query: str, limit: int) -> list[Track]:
            raise TimeoutError

    with pytest.raises(SearchBusyError):
        await SearchService([EmptyProvider(), FailedProvider()]).search("Wonderwall", 1)


@pytest.mark.asyncio
async def test_provider_quota_is_checked_after_slot_admission() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    admissions = 0

    class BlockedProvider:
        name = Provider.ITUNES

        async def asearch(self, query: str, limit: int) -> list[Track]:
            entered.set()
            await release.wait()
            return []

    async def admit(provider: Provider) -> bool:
        nonlocal admissions
        admissions += 1
        return True

    service = SearchService(
        [BlockedProvider()], timeout_seconds=0.05, provider_parallelism=1, admit=admit
    )
    first = asyncio.create_task(service.search("first", 1))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        with pytest.raises(SearchBusyError):
            await service.search("second", 1)
        assert admissions == 1
    finally:
        release.set()
        await service.aclose()
        try:
            await first
        except SearchBusyError:
            pass


@pytest.mark.asyncio
async def test_cancelled_provider_admission_releases_slot() -> None:
    entered = asyncio.Event()
    calls = 0

    class EmptyProvider:
        name = Provider.ITUNES

        async def asearch(self, query: str, limit: int) -> list[Track]:
            return []

    async def admit(provider: Provider) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await asyncio.Event().wait()
        return True

    service = SearchService(
        [EmptyProvider()], timeout_seconds=0.2, provider_parallelism=1, admit=admit
    )
    first = asyncio.create_task(service.search("first", 1))
    await asyncio.wait_for(entered.wait(), timeout=1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await service.search("second", 1) == []
    assert calls == 2


@pytest.mark.asyncio
async def test_provider_admission_obeys_search_deadline() -> None:
    class EmptyProvider:
        name = Provider.ITUNES

        async def asearch(self, query: str, limit: int) -> list[Track]:
            raise AssertionError("provider search started after the deadline")

    async def admit(provider: Provider) -> bool:
        await asyncio.Event().wait()
        return True

    service = SearchService([EmptyProvider()], timeout_seconds=0.05, admit=admit)
    with pytest.raises(SearchBusyError):
        await asyncio.wait_for(service.search("slow admission", 1), timeout=0.5)
