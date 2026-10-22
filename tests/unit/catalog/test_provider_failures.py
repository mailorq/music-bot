import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from curl_cffi.requests.exceptions import HTTPError
from soundcloud.requests import Request
from spotipy.exceptions import SpotifyException, SpotifyOauthError

from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid, DirectResolver
from music_bot.catalog.gate import ProviderGate
from music_bot.catalog.providers import SoundcloudProvider, SpotifyProvider, YoutubeMusicProvider
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.models import Provider, Track


@pytest.mark.parametrize("status", [500, 503, 429, 404])
def test_soundcloud_http_errors_are_not_successful_empty_results(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        monkeypatch.setattr(Request, "base", f"http://127.0.0.1:{server.server_port}")
        provider = SoundcloudProvider("offline-id")
        try:
            with pytest.raises(HTTPError):
                provider.search("track title", 1)
            with pytest.raises(ValueError if status == 404 else HTTPError):
                provider.lookup(parse_direct_track_url("https://soundcloud.com/artist/song"))
        finally:
            server.shutdown()
            thread.join(timeout=3)
        assert not thread.is_alive()


def test_youtube_search_rejects_injected_video_identity() -> None:
    provider = YoutubeMusicProvider.__new__(YoutubeMusicProvider)
    provider._client = SimpleNamespace(
        search=lambda *args, **kwargs: [
            {
                "videoId": "abcdefghijk&v=xxxxxxxxxxx",
                "title": "song",
                "artists": [{"name": "artist"}],
                "duration_seconds": 180,
            }
        ]
    )
    assert provider.search("artist song", 1) == []


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 503])
def test_spotify_lookup_distinguishes_missing_track_from_service_failure(status: int) -> None:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        provider = SpotifyProvider("offline-id", "offline-secret")
        provider._client.prefix = f"http://127.0.0.1:{server.server_port}/v1/"
        provider._client._auth = "offline-token"
        provider._client._session.trust_env = False
        try:
            with pytest.raises(ValueError if status in {400, 404} else SpotifyException):
                provider.lookup(
                    parse_direct_track_url("https://open.spotify.com/track/0000000000000000000000")
                )
        finally:
            provider.close()
            server.shutdown()
            thread.join(timeout=3)
        assert not thread.is_alive()
    assert requests == ["/v1/tracks/0000000000000000000000"]


def test_spotify_lookup_does_not_hide_token_failures_as_invalid_tracks() -> None:
    def track(track_id: str) -> None:
        raise SpotifyOauthError("offline token failure", error="invalid_client")

    provider = SpotifyProvider.__new__(SpotifyProvider)
    provider._client = SimpleNamespace(track=track)
    with pytest.raises(SpotifyOauthError):
        provider.lookup(
            parse_direct_track_url("https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl")
        )


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://open.spotify.com/track/0HNYNlw8qpQl0tIV6eDiJm",
        "https://open.spotify.com/album/11dFghVXANMlKmJXsNCbNl",
    ],
)
def test_spotify_search_rejects_mismatched_external_identity(bad_url: str) -> None:
    provider = SpotifyProvider.__new__(SpotifyProvider)
    provider._client = SimpleNamespace(
        search=lambda **kwargs: {
            "tracks": {
                "items": [
                    {
                        "id": "11dFghVXANMlKmJXsNCbNl",
                        "name": "song",
                        "artists": [{"name": "artist"}],
                        "album": {"images": []},
                        "external_urls": {"spotify": bad_url},
                        "duration_ms": 180000,
                    },
                    {
                        "id": "0HNYNlw8qpQl0tIV6eDiJm",
                        "name": "valid song",
                        "artists": [{"name": "artist"}],
                        "album": {"images": []},
                        "external_urls": {
                            "spotify": "https://open.spotify.com/track/0HNYNlw8qpQl0tIV6eDiJm"
                        },
                        "duration_ms": 180000,
                    },
                ]
            }
        }
    )
    tracks = provider.search("artist song", 2)
    assert len(tracks) == 1
    assert tracks[0].provider_id == "0HNYNlw8qpQl0tIV6eDiJm"


def test_malformed_optional_artwork_does_not_discard_track() -> None:
    track = Track(
        provider=Provider.YOUTUBE,
        provider_id="abcdefghijk",
        title="song",
        artist="artist",
        url="https://www.youtube.com/watch?v=abcdefghijk",
        duration_seconds=180,
        artwork_url="https://[broken",
    )
    assert track.artwork_url is None


@pytest.mark.parametrize("code", [1, 2, 9])
async def test_extractor_exit_distinguishes_rejection_from_outage(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    import subprocess

    async def failed(*args: object, **kwargs: object) -> bytes:
        raise subprocess.CalledProcessError(code, "extractor")

    monkeypatch.setattr("music_bot.catalog.direct.run_python", failed)
    gate = ProviderGate()
    gate.failed(Provider.YOUTUBE)
    resolver = DirectResolver(None, None, gate=gate)
    try:
        with pytest.raises(DirectMetadataInvalid if code == 2 else DirectMetadataBusy):
            await resolver.resolve(
                parse_direct_track_url("https://www.youtube.com/watch?v=abcdefghijk")
            )
        assert gate._failures["youtube"] == (0 if code == 2 else 2)
    finally:
        await resolver.aclose()
