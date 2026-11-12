from contextlib import closing, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest
import requests
from yt_dlp import YoutubeDL

from music_bot.catalog import direct_extract, youtube_search
from music_bot.catalog.providers import SoundcloudProvider, SpotifyProvider
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.media import download, matching
from music_bot.media.errors import DownloadError
from music_bot.models import Track
from music_bot.runtime.processes import _child_environment


@pytest.fixture
def proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")


def test_spotify_both_sessions_ignore_proxy_environment(proxy_environment: None) -> None:
    with closing(SpotifyProvider("test-client", "test-secret")) as provider:
        for session in (provider._client._session, provider._credentials._session):
            assert not session.trust_env
            settings = session.merge_environment_settings(
                "https://api.spotify.com", {}, None, None, None
            )
            assert settings["proxies"] == {}


def test_spotify_constructor_failure_closed_both_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    closers = []

    class Session(requests.Session):
        def __init__(self) -> None:
            super().__init__()
            closer = Mock(wraps=self.close)
            monkeypatch.setattr(self, "close", closer)
            closers.append(closer)

    monkeypatch.setattr(requests, "Session", Session)
    monkeypatch.setattr("spotipy.Spotify", Mock(side_effect=RuntimeError("initialization failed")))
    with pytest.raises(RuntimeError, match="initialization failed"):
        SpotifyProvider("test-client", "test-secret")
    assert len(closers) == 2 and all(closer.call_count >= 1 for closer in closers)


@pytest.mark.parametrize("operation", ["search", "lookup"])
def test_soundcloud_disables_proxy_before_api_call(
    monkeypatch: pytest.MonkeyPatch, operation: str, proxy_environment: None
) -> None:
    provider = SoundcloudProvider("test-client")
    client = provider._client_type(client_id="test-client")
    with closing(client._session):
        monkeypatch.setattr(provider, "_client_type", lambda **kwargs: client)

        def stopped(*args: object, **kwargs: object) -> None:
            assert client._session.trust_env is False
            assert client._session.proxies == {"all": ""}
            raise RuntimeError("checked before network")

        monkeypatch.setattr(client, "search_tracks", stopped)
        monkeypatch.setattr(client, "resolve", stopped)
        with pytest.raises(RuntimeError, match="checked before network"):
            if operation == "search":
                provider.search("test track", 1)
            else:
                provider.lookup(parse_direct_track_url("https://soundcloud.com/test/track"))


def test_native_children_inherit_only_runtime_environment(
    monkeypatch: pytest.MonkeyPatch, proxy_environment: None
) -> None:
    monkeypatch.setenv("PATH", "test-path")
    monkeypatch.setenv("DENO_DIR", "/tmp/fixture-deno")
    credentials = (
        "BOT_TOKEN",
        "WEBHOOK_SECRET",
        "DATABASE_SYNC_URL",
        "RABBITMQ_URL",
        "REDIS_URL",
        "SPOTIFY_CLIENT_SECRET",
        "FIXTURE_CREDENTIAL",
    )
    for key in credentials:
        monkeypatch.setenv(key, "fixture-only")
    monkeypatch.setenv("fTp_PrOxY", "http://127.0.0.1:9")
    environment = _child_environment()
    assert not any(key.casefold().endswith("_proxy") for key in environment)
    assert not set(credentials).intersection(environment)
    assert environment["PATH"] == "test-path"
    assert environment["DENO_DIR"] == "/tmp/fixture-deno"
    assert environment["MUSIC_BOT_PARENT_PID"].isdecimal()


def test_soundcloud_actual_transport_ignores_environment_proxy(
    monkeypatch: pytest.MonkeyPatch, proxy_environment: None
) -> None:
    seen = []

    class Receiver(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.server.server_port)
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as proxy:
        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as target:
            threads = [
                Thread(target=server.serve_forever, daemon=True) for server in (proxy, target)
            ]
            for thread in threads:
                thread.start()
            monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
            provider = SoundcloudProvider("test-client")
            client = provider._client_type(client_id="test-client")
            url = f"http://127.0.0.1:{target.server_port}/controlled-probe"
            try:
                with closing(client._session):
                    client._session.timeout = 2
                    client._session.trust_env = False
                    assert client._session.get(url).status_code == 200
                    assert seen == [proxy.server_port]
                    monkeypatch.setattr(provider, "_client_type", lambda **kwargs: client)

                    def fetch(*args: object, **kwargs: object) -> list[object]:
                        assert client._session.get(url).status_code == 200
                        return []

                    monkeypatch.setattr(client, "search_tracks", fetch)
                    assert provider.search("test track", 1) == []
                    assert seen == [proxy.server_port, target.server_port]
            finally:
                for server in (proxy, target):
                    server.shutdown()
                for thread in threads:
                    thread.join(timeout=3)
                    assert not thread.is_alive()


@pytest.mark.parametrize("operation", ["direct", "youtube", "bandcamp", "download", "match"])
def test_ytdlp_cannot_inherit_proxy_from_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str, proxy_environment: None
) -> None:
    modules = {
        "direct": direct_extract,
        "youtube": youtube_search,
        "bandcamp": direct_extract,
        "download": download,
        "match": matching,
    }

    def inspect_transport(options: dict[str, object]) -> None:
        with YoutubeDL(options) as actual:
            assert not actual.proxies.get("https")
            assert not actual.proxies.get("http")
        raise DownloadError("checked before network")

    monkeypatch.setattr(modules[operation], "YoutubeDL", inspect_transport)
    direct = parse_direct_track_url(
        "https://artist.bandcamp.com/track/song"
        if operation == "bandcamp"
        else "https://www.youtube.com/watch?v=abcdefghijk"
    )
    track = Track(
        provider=direct.provider,
        provider_id=direct.track_id,
        title="Test track",
        artist="Test artist",
        duration_seconds=180,
        url=direct.clean_url,
    )
    if operation == "match":
        monkeypatch.setattr(matching, "selection_deadline", nullcontext)
        monkeypatch.setattr(matching, "YoutubeMusicProvider", lambda: Mock(search=lambda *a: []))
    with pytest.raises(DownloadError, match="checked before network"):
        if operation in {"direct", "bandcamp"}:
            direct_extract.extract(direct)
        elif operation == "youtube":
            youtube_search.search("test track", 1)
        elif operation == "download":
            download.MediaDownloader().download(track, tmp_path)
        else:
            matching.select_source(track)
