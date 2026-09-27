from typing import Any

import httpx
import pytest

from music_bot.direct import DirectMetadataInvalid, DirectResolver
from music_bot.direct_extract import extract
from music_bot.models import Provider
from music_bot.url_parser import parse_direct_track_url


@pytest.mark.asyncio
async def test_apple_lookup_accepts_only_requested_song_and_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requested = parse_direct_track_url("https://music.apple.com/us/album/album/123?i=456")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "itunes.apple.com"
        assert request.url.params["id"] == "456"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "kind": "song",
                        "trackId": 123,
                        "trackName": "Wrong",
                        "artistName": "A",
                        "trackTimeMillis": 30000,
                    },
                    {
                        "kind": "song",
                        "trackId": 456,
                        "trackName": "Valid",
                        "artistName": "A",
                        "trackTimeMillis": 1200000,
                    },
                ]
            },
        )

    original = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return original(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr("music_bot.direct.httpx.AsyncClient", client)
    track = await DirectResolver(None, None).resolve(requested)
    assert track.provider is Provider.ITUNES
    assert track.provider_id == "456"
    assert track.duration_seconds == 1200
    assert track.direct


@pytest.mark.asyncio
async def test_apple_lookup_rejects_short_track(monkeypatch: pytest.MonkeyPatch) -> None:
    requested = parse_direct_track_url("https://music.apple.com/us/song/title/456")
    original = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return original(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "kind": "song",
                                "trackId": 456,
                                "trackName": "Short",
                                "artistName": "A",
                                "trackTimeMillis": 29999,
                            }
                        ]
                    },
                )
            ),
            **kwargs,
        )

    monkeypatch.setattr("music_bot.direct.httpx.AsyncClient", client)
    with pytest.raises(DirectMetadataInvalid):
        await DirectResolver(None, None).resolve(requested)


def test_direct_extractor_rejects_playlist_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeYdl:
        def __init__(self, options: dict[str, Any]) -> None:
            assert options["noplaylist"] is True

        def __enter__(self) -> FakeYdl:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_info(self, url: str, download: bool) -> dict[str, object]:
            return {"entries": [{"id": "dQw4w9WgXcQ"}]}

    monkeypatch.setattr("music_bot.direct_extract.YoutubeDL", FakeYdl)
    direct = parse_direct_track_url("https://music.youtube.com/watch?v=dQw4w9WgXcQ")
    with pytest.raises(ValueError, match="single track"):
        extract(direct)
