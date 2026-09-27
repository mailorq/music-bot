import pytest

from music_bot.models import Provider
from music_bot.url_parser import (
    InvalidTrackUrl,
    UnsupportedTrackResource,
    looks_like_url,
    parse_direct_track_url,
)


@pytest.mark.parametrize(
    ("url", "provider", "identifier", "clean"),
    [
        (
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&index=4",
            Provider.YOUTUBE_MUSIC,
            "dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        ),
        (
            "https://youtu.be/dQw4w9WgXcQ?si=sample",
            Provider.YOUTUBE,
            "dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        ),
        (
            "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl?si=sample",
            Provider.SPOTIFY,
            "11dFghVXANMlKmJXsNCbNl",
            "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        ),
        (
            "https://music.apple.com/us/album/example/123456?i=987654&uo=4",
            Provider.ITUNES,
            "987654",
            "https://music.apple.com/us/album/example/123456?i=987654",
        ),
        (
            "https://music.apple.com/us/song/example/987654?uo=4",
            Provider.ITUNES,
            "987654",
            "https://music.apple.com/us/song/example/987654",
        ),
        (
            "https://www.soundcloud.com/artist/example-track?si=sample",
            Provider.SOUNDCLOUD,
            "artist/example-track",
            "https://soundcloud.com/artist/example-track",
        ),
        (
            "https://artist.bandcamp.com/track/example-track?from=search",
            Provider.BANDCAMP,
            "artist/example-track",
            "https://artist.bandcamp.com/track/example-track",
        ),
    ],
)
def test_direct_track_url_is_canonical(
    url: str, provider: Provider, identifier: str, clean: str
) -> None:
    parsed = parse_direct_track_url(url)
    assert parsed.provider is provider
    assert parsed.track_id == identifier
    assert parsed.clean_url == clean


@pytest.mark.parametrize(
    "url",
    [
        "http://malicious.com/test",
        "https://open.spotify.com.evil.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://127.0.0.1/test",
        "https://2130706433/test",
        "https://0x7f000001/test",
        "https://0177.0.0.1/test",
        "https://open.spotify.com:443/track/11dFghVXANMlKmJXsNCbNl",
        "https://user:password@open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://open.spotify.com%2eevil.com/track/11dFghVXANMlKmJXsNCbNl",
        "https://youtube.com/watch?v=xxx&list=PL123",
        "https://youtube.com/watch?v=dQw4w9WgXcQ&v=dQw4w9WgXcQ",
        "https://artist.bandcamp.com/track/example%2fother",
        "https://xn--evil.bandcamp.com/track/song",
        "https://soundcloud.com/artist/example-track#fragment",
        "https://soundcloud.com/artist/example-track\nhttps://evil.com",
        "https://music.apple.com/us/song/example/123?i=456",
        "https://music.apple.com/us/song/example/123?i=123&i=123",
    ],
)
def test_untrusted_or_ambiguous_urls_are_rejected(url: str) -> None:
    with pytest.raises(InvalidTrackUrl):
        parse_direct_track_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PL123",
        "https://open.spotify.com/album/11dFghVXANMlKmJXsNCbNl",
        "https://open.spotify.com/playlist/11dFghVXANMlKmJXsNCbNl",
        "https://music.apple.com/us/album/example/123456",
        "https://soundcloud.com/artist/sets/example",
        "https://soundcloud.com/artist",
        "https://artist.bandcamp.com/album/example",
    ],
)
def test_trusted_non_track_resources_are_rejected(url: str) -> None:
    with pytest.raises(UnsupportedTrackResource):
        parse_direct_track_url(url)


def test_url_like_text_is_not_routed_to_catalog_search() -> None:
    assert looks_like_url("https://evil.com/test")
    assert looks_like_url("open.spotify.com/track/example")
    assert not looks_like_url("Oasis Wonderwall")
    assert not looks_like_url("Mr. Brightside")
    assert looks_like_url("example.org")
