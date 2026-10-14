import asyncio
from typing import Any

import httpx
import pytest

from music_bot.catalog.bandcamp_search import search as bandcamp_search
from music_bot.catalog.providers import iTunesSearchAdapter
from music_bot.catalog.search import SearchBusyError, SearchService
from music_bot.catalog.youtube_search import search as youtube_search
from music_bot.models import Provider, Track


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self.payload


async def test_itunes_filters_raw_millisecond_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "itunes.apple.com"
        assert request.url.path == "/search"
        assert request.url.params["entity"] == "song"
        records = [
            {
                "trackId": index,
                "trackName": "Wonderwall",
                "artistName": "Oasis",
                "trackTimeMillis": duration,
                "trackViewUrl": f"https://music.apple.com/us/song/{index}",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/art.jpg",
            }
            for index, duration in enumerate((29_999, 30_000, 1_200_000, 1_200_001))
        ]
        return httpx.Response(200, json={"results": records})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "music_bot.catalog.providers.httpx.AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs),
    )
    tracks = await iTunesSearchAdapter().asearch("oasis wonderwall", 4)

    assert [track.provider_id for track in tracks] == ["1", "2"]
    assert [track.duration_seconds for track in tracks] == [30, 1200]
    assert all(track.isrc is None for track in tracks)


def test_bandcamp_uses_public_track_pages_and_validates_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Client:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def post(self, url: str, json: dict[str, object]) -> FakeResponse:
            assert json["search_filter"] == "t"
            results = [
                {
                    "type": "t",
                    "id": index,
                    "name": "Live Set",
                    "band_name": "Artist",
                    "item_url_path": link,
                    "img": "https://f4.bcbits.com/img/123.jpg",
                }
                for index, link in enumerate(
                    (
                        "https://artist.bandcamp.com/track/live-set",
                        "https://evil.example/track/live-set",
                        "https://artist.bandcamp.com/track/too-long",
                    )
                )
            ]
            return FakeResponse({"auto": {"results": results}})

    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            assert not download
            return {
                "duration": 1201 if url.endswith("too-long") else 30,
                "extractor_key": "Bandcamp",
                "webpage_url": url,
            }

    monkeypatch.setattr("music_bot.catalog.bandcamp_search.httpx.Client", Client)
    monkeypatch.setattr("music_bot.catalog.bandcamp_search.YoutubeDL", FakeYdl)

    tracks = bandcamp_search("live set", 3)
    assert len(tracks) == 1
    assert tracks[0].provider is Provider.BANDCAMP
    assert tracks[0].duration_seconds == 30


@pytest.mark.asyncio
async def test_youtube_fallback_runs_only_after_successful_empty_music_search() -> None:
    class Primary:
        name = Provider.YOUTUBE_MUSIC

        def __init__(self, fail: bool) -> None:
            self.fail = fail

        async def asearch(self, query: str, limit: int) -> list[Track]:
            if self.fail:
                raise OSError("provider down")
            return []

    class Fallback:
        name = Provider.YOUTUBE

        def __init__(self) -> None:
            self.calls = 0

        async def asearch(self, query: str, limit: int) -> list[Track]:
            self.calls += 1
            return []

    fallback = Fallback()
    assert await SearchService([Primary(False)], youtube_fallback=fallback).search("live", 2) == []
    assert fallback.calls == 1
    fallback.calls = 0
    with pytest.raises(SearchBusyError):
        await SearchService([Primary(True)], youtube_fallback=fallback).search("live", 2)
    assert fallback.calls == 0


@pytest.mark.asyncio
async def test_youtube_fallback_starts_before_slow_provider_finishes() -> None:
    class Primary:
        name = Provider.YOUTUBE_MUSIC

        async def asearch(self, query: str, limit: int) -> list[Track]:
            return []

    class Slow:
        name = Provider.BANDCAMP

        async def asearch(self, query: str, limit: int) -> list[Track]:
            await asyncio.sleep(0.3)
            return []

    class Fallback:
        name = Provider.YOUTUBE

        def __init__(self) -> None:
            self.called = False

        async def asearch(self, query: str, limit: int) -> list[Track]:
            self.called = True
            return []

    fallback = Fallback()
    service = SearchService([Primary(), Slow()], timeout_seconds=0.1, youtube_fallback=fallback)
    with pytest.raises(SearchBusyError):
        await service.search("live", 2)
    assert fallback.called
    await service.aclose()


@pytest.mark.parametrize("invalid_duration", [29, 1201, None, True, float("nan"), 10**1000])
def test_youtube_fallback_parses_bounded_results(
    monkeypatch: pytest.MonkeyPatch, invalid_duration: object
) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            assert options["extract_flat"] == "in_playlist"

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            assert url == "ytsearch2:live"
            return {
                "entries": [
                    {
                        "id": "shortshort1",
                        "title": "Invalid",
                        "uploader": "Artist",
                        "duration": invalid_duration,
                        "url": "https://www.youtube.com/watch?v=shortshort1",
                    },
                    {
                        "id": "abcdefghijk",
                        "title": "Live",
                        "uploader": "Artist",
                        "duration": 1200,
                        "url": "https://www.youtube.com/watch?v=abcdefghijk",
                        "thumbnails": [{"url": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}],
                    },
                ]
            }

    monkeypatch.setattr("music_bot.catalog.youtube_search.YoutubeDL", FakeYdl)
    tracks = youtube_search("live", 2)
    assert len(tracks) == 1
    assert tracks[0].provider is Provider.YOUTUBE
    assert tracks[0].provider_id == "abcdefghijk"
    assert tracks[0].artwork_url == "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"


def test_youtube_flat_search_does_not_expand_each_video(monkeypatch: pytest.MonkeyPatch) -> None:
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.youtube import YoutubeSearchIE

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("search must not expand individual videos")

    with YoutubeDL({"extract_flat": "in_playlist", "quiet": True}) as ydl:
        entry = YoutubeSearchIE(ydl)._extract_video(
            {
                "videoId": "abcdefghijk",
                "title": {"simpleText": "Song"},
                "lengthText": {"simpleText": "3:00"},
                "ownerText": {"simpleText": "Artist"},
                "thumbnail": {
                    "thumbnails": [{"url": "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"}]
                },
            }
        )
        playlist = {"_type": "playlist", "id": "query", "title": "query", "entries": [entry]}
        ydl.add_default_extra_info(playlist, YoutubeSearchIE(ydl), "ytsearch1:Song")
        monkeypatch.setattr(ydl, "extract_info", forbidden)
        payload = ydl.process_ie_result(playlist, download=False)

    class SearchResult:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> SearchResult:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, *args: object, **kwargs: object) -> dict[str, Any]:
            return payload

    monkeypatch.setattr("music_bot.catalog.youtube_search.YoutubeDL", SearchResult)
    tracks = youtube_search("Song", 1)
    assert len(tracks) == 1
    assert tracks[0].url == "https://www.youtube.com/watch?v=abcdefghijk"
    assert tracks[0].duration_seconds == 180
    assert tracks[0].artist == "Artist"
    assert tracks[0].artwork_url == "https://i.ytimg.com/vi/abcdefghijk/hqdefault.jpg"
