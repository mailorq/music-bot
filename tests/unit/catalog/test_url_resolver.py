import httpx
import pytest

from music_bot.catalog.direct import DirectMetadataBusy, DirectMetadataInvalid
from music_bot.catalog.url_resolver import SoundcloudShortResolver, SpotifyShortResolver
from music_bot.models import Provider

_SHORT_URL = "https://spotify.link/AbC123"
_TRACK_ID = "11dFghVXANMlKmJXsNCbNl"


def _embed(resource: str = "track", identifier: str = _TRACK_ID) -> dict[str, str]:
    return {
        "provider_name": "Spotify",
        "html": (
            '<iframe src="https://open.spotify.com/embed/'
            f'{resource}/{identifier}?utm_source=oembed"></iframe>'
        ),
    }


def _client(
    monkeypatch: pytest.MonkeyPatch,
    handler: httpx.MockTransport,
) -> None:
    original = httpx.AsyncClient

    def factory(**kwargs: object) -> httpx.AsyncClient:
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return original(transport=handler, **kwargs)

    monkeypatch.setattr("music_bot.catalog.url_resolver.httpx.AsyncClient", factory)


@pytest.mark.asyncio
async def test_spotify_short_link_uses_fixed_oembed_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url.copy_with(query=None)) == "https://open.spotify.com/oembed"
        assert request.url.params["url"] == _SHORT_URL
        return httpx.Response(200, json=_embed())

    _client(monkeypatch, httpx.MockTransport(respond))
    direct = await SpotifyShortResolver().resolve(_SHORT_URL)
    assert direct.provider is Provider.SPOTIFY
    assert direct.track_id == _TRACK_ID
    assert direct.clean_url == f"https://open.spotify.com/track/{_TRACK_ID}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=_embed("album")),
        httpx.Response(200, json=_embed("playlist")),
        httpx.Response(200, json={"provider_name": "Spotify", "html": "<iframe></iframe>"}),
        httpx.Response(200, json={"provider_name": "Other", "html": _embed()["html"]}),
        httpx.Response(200, json={"provider_name": "Spotify", "html": _embed()["html"] * 2}),
        httpx.Response(200, content=b"{"),
        httpx.Response(200, content=b"x" * (16 * 1024 + 1)),
        httpx.Response(404),
    ],
)
async def test_spotify_short_link_rejects_non_track_or_invalid_oembed(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> None:
    _client(monkeypatch, httpx.MockTransport(lambda request: response))
    with pytest.raises(DirectMetadataInvalid):
        await SpotifyShortResolver().resolve(_SHORT_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 429, 503])
async def test_spotify_short_link_does_not_follow_redirect_or_retry_failure(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status, headers={"Location": "http://169.254.169.254/latest/meta-data"}
        )

    _client(monkeypatch, httpx.MockTransport(respond))
    with pytest.raises(DirectMetadataBusy):
        await SpotifyShortResolver().resolve(_SHORT_URL)
    assert calls == 1


@pytest.mark.asyncio
async def test_spotify_short_link_network_timeout_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    _client(monkeypatch, httpx.MockTransport(timeout))
    with pytest.raises(DirectMetadataBusy):
        await SpotifyShortResolver().resolve(_SHORT_URL)


@pytest.mark.asyncio
async def test_soundcloud_short_link_accepts_one_canonical_track_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert request.method == "HEAD"
        return httpx.Response(
            302,
            headers={"Location": "https://soundcloud.com/artist/example-track?utm=share"},
        )

    _client(monkeypatch, httpx.MockTransport(respond))
    direct = await SoundcloudShortResolver().resolve("https://on.soundcloud.com/AbC123")
    assert direct.provider is Provider.SOUNDCLOUD
    assert direct.clean_url == "https://soundcloud.com/artist/example-track"
    assert calls == ["https://on.soundcloud.com/AbC123"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "http://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/test",
        "https://soundcloud.com.evil.com/artist/track",
        "https://soundcloud.com:443/artist/track",
        "https://soundcloud.com/artist/sets/album",
        "https://soundcloud.com/artist",
        "/artist/track",
        "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
    ],
)
async def test_soundcloud_short_link_rejects_unsafe_redirect_without_following(
    monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(302, headers={"Location": location})

    _client(monkeypatch, httpx.MockTransport(respond))
    with pytest.raises(DirectMetadataInvalid):
        await SoundcloudShortResolver().resolve("https://on.soundcloud.com/AbC123")
    assert calls == 1
