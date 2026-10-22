from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from music_bot.catalog.metadata import apple_metadata, extracted_metadata, spotify_metadata
from music_bot.catalog.providers import SpotifyProvider
from music_bot.catalog.url_parser import parse_direct_track_url
from music_bot.media.tags import metadata_arguments
from music_bot.models import CatalogMetadata, Provider, Track


def spotify_payload() -> dict:
    return {
        "id": "11dFghVXANMlKmJXsNCbNl",
        "name": "Song",
        "artists": [{"name": "Artist"}, {"name": "Guest"}],
        "album": {
            "name": "Album",
            "artists": [{"name": "Various Artists"}],
            "images": [],
            "release_date": "2020-02",
            "release_date_precision": "month",
        },
        "external_urls": {"spotify": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl"},
        "duration_ms": 180000,
        "track_number": 3,
        "disc_number": 2,
        "explicit": True,
        "external_ids": {"isrc": "USABC2000001"},
    }


def test_spotify_search_and_direct_preserve_authoritative_metadata() -> None:
    payload = spotify_payload()
    provider = SpotifyProvider.__new__(SpotifyProvider)
    provider._client = SimpleNamespace(
        search=lambda **_: {"tracks": {"items": [payload]}}, track=lambda _: payload
    )
    found = provider.search("Song Artist", 1)[0]
    direct = provider.lookup(parse_direct_track_url(payload["external_urls"]["spotify"]))
    assert found.metadata == direct.metadata
    assert direct.metadata == CatalogMetadata(
        artists=("Artist", "Guest"),
        album="Album",
        album_artists=("Various Artists",),
        release_date="2020-02",
        track_number=3,
        disc_number=2,
        explicit=True,
    )
    assert direct.isrc == "USABC2000001"
    tags = metadata_arguments(direct)
    assert "artist=Artist; Guest" in tags and "album_artist=Various Artists" in tags
    assert "date=2020-02" in tags and "ISRC=USABC2000001" in tags
    assert tags[:2] == ["-map_metadata", "-1"]


@pytest.mark.parametrize("linked", [True, False])
def test_spotify_relink_requires_evidence_and_retains_requested_identity(linked: bool) -> None:
    payload = spotify_payload()
    requested = "0HNYNlw8qpQl0tIV6eDiJm"
    if linked:
        payload["linked_from"] = {"id": requested}
    provider = SpotifyProvider.__new__(SpotifyProvider)
    provider._client = SimpleNamespace(track=lambda _: payload)
    direct = parse_direct_track_url(f"https://open.spotify.com/track/{requested}")
    if not linked:
        with pytest.raises(ValueError):
            provider.lookup(direct)
    else:
        track = provider.lookup(direct)
        assert track.provider_id == requested and track.url == direct.clean_url
        assert track.resolved_provider_id == payload["id"]


def test_optional_metadata_failure_does_not_invent_album_credits() -> None:
    metadata = apple_metadata(
        {
            "artistName": "Artist & Guest",
            "collectionName": "Album",
            "releaseDate": "invalid",
            "trackNumber": True,
            "discNumber": -1,
            "trackExplicitness": "unknown",
        }
    )
    assert metadata.artists == ("Artist & Guest",)
    assert metadata.album_artists == () and metadata.release_date is None
    assert (
        metadata.track_number is None and metadata.disc_number is None and metadata.explicit is None
    )
    assert (
        spotify_metadata(
            {
                "album": {
                    "name": "\x00bad",
                    "release_date": "2020-02-31",
                    "release_date_precision": "day",
                }
            }
        ).album
        is None
    )
    assert (
        extracted_metadata({"album": "Own album", "release_date": "20240102"}).release_date
        == "2024-01-02"
    )


def test_apple_metadata_preserves_compilation_credit_and_numbers() -> None:
    metadata = apple_metadata(
        {
            "artistName": "Artist",
            "collectionName": "Album",
            "collectionArtistName": "Various Artists",
            "releaseDate": "2020-02-29T12:00:00Z",
            "trackNumber": 2,
            "trackCount": 12,
            "discNumber": 1,
            "discCount": 2,
            "trackExplicitness": "cleaned",
        }
    )
    assert metadata.album_artists == ("Various Artists",) and metadata.release_date == "2020-02-29"
    assert metadata.explicit is False
    track = Track(
        provider=Provider.ITUNES,
        provider_id="123",
        title="Song",
        artist="Artist",
        url="https://music.apple.com/us/song/123",
        duration_seconds=180,
        metadata=metadata,
    )
    assert "track=2/12" in metadata_arguments(track) and "disc=1/2" in metadata_arguments(track)
    assert Track.model_validate_json(track.model_dump_json()) == track


def test_old_job_payload_remains_valid_and_new_labels_reject_controls() -> None:
    data = {
        "provider": "spotify",
        "provider_id": "11dFghVXANMlKmJXsNCbNl",
        "title": "Song",
        "artist": "Artist",
        "url": "https://open.spotify.com/track/11dFghVXANMlKmJXsNCbNl",
        "duration_seconds": 180,
    }
    track = Track.model_validate_json(__import__("json").dumps(data))
    assert track.metadata is None
    with pytest.raises(ValidationError):
        CatalogMetadata(artists=("Artist\nInjected",))
    with pytest.raises(ValidationError):
        CatalogMetadata(release_date="2020-02-31")
