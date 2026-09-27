import httpx
import pytest

from music_bot.direct import DirectMetadataBusy, DirectMetadataInvalid
from music_bot.models import Provider
from music_bot.url_resolver import SpotifyShortResolver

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

    monkeypatch.setattr("music_bot.url_resolver.httpx.AsyncClient", factory)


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
