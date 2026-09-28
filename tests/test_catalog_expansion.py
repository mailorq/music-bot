import subprocess
import time
from typing import Any

import orjson
import pytest

from music_bot.bandcamp_search import search as bandcamp_search
from music_bot.models import Provider, Track
from music_bot.providers import BandcampAdapter, iTunesSearchAdapter
from music_bot.search import SearchBusyError, SearchService
from music_bot.youtube_search import search as youtube_search


class FakeResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, object]:
        return self.payload


def test_itunes_filters_raw_millisecond_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs["follow_redirects"] is False

        def __enter__(self) -> Client:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, params: dict[str, object]) -> FakeResponse:
            assert url == "https://itunes.apple.com/search"
            assert params["entity"] == "song"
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
            return FakeResponse({"results": records})

    monkeypatch.setattr("music_bot.providers.httpx.Client", Client)
    tracks = iTunesSearchAdapter().search("oasis wonderwall", 4)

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

    monkeypatch.setattr("music_bot.bandcamp_search.httpx.Client", Client)
    monkeypatch.setattr("music_bot.bandcamp_search.YoutubeDL", FakeYdl)

    tracks = bandcamp_search("live set", 3)
    assert len(tracks) == 1
    assert tracks[0].provider is Provider.BANDCAMP
    assert tracks[0].duration_seconds == 30


def test_bandcamp_adapter_has_wall_clock_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["timeout"] == 4
        assert kwargs["input"] == orjson.dumps({"query": "live set", "limit": 1})
        raise subprocess.TimeoutExpired("bandcamp", 4)

    monkeypatch.setattr("music_bot.providers.subprocess.run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        BandcampAdapter().search("live set", 1)


@pytest.mark.asyncio
async def test_youtube_fallback_runs_only_after_successful_empty_music_search() -> None:
    class Primary:
        name = Provider.YOUTUBE_MUSIC

        def __init__(self, fail: bool) -> None:
            self.fail = fail

        def search(self, query: str, limit: int) -> list[Track]:
            if self.fail:
                raise OSError("provider down")
            return []

    class Fallback:
        name = Provider.YOUTUBE

        def __init__(self) -> None:
            self.calls = 0

        def search(self, query: str, limit: int) -> list[Track]:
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

        def search(self, query: str, limit: int) -> list[Track]:
            return []

    class Slow:
        name = Provider.BANDCAMP

        def search(self, query: str, limit: int) -> list[Track]:
            time.sleep(0.3)
            return []

    class Fallback:
        name = Provider.YOUTUBE

        def __init__(self) -> None:
            self.called = False

        def search(self, query: str, limit: int) -> list[Track]:
            self.called = True
            return []

    fallback = Fallback()
    service = SearchService([Primary(), Slow()], timeout_seconds=0.1, youtube_fallback=fallback)
    with pytest.raises(SearchBusyError):
        await service.search("live", 2)
    assert fallback.called
    await service.aclose()


def test_youtube_fallback_parses_bounded_results(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            pass

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            assert url == "ytsearch2:live"
            return {
                "entries": [
                    {
                        "id": "abcdefghijk",
                        "title": "Live",
                        "uploader": "Artist",
                        "duration": 1200,
                        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
                    },
                    {
                        "id": "shortshort1",
                        "title": "Short",
                        "uploader": "Artist",
                        "duration": 29,
                        "webpage_url": "https://www.youtube.com/watch?v=shortshort1",
                    },
                ]
            }

    monkeypatch.setattr("music_bot.youtube_search.YoutubeDL", FakeYdl)
    tracks = youtube_search("live", 2)
    assert len(tracks) == 1
    assert tracks[0].provider is Provider.YOUTUBE
