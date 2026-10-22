import re
import unicodedata
from datetime import date
from typing import Any

from music_bot.models import CatalogMetadata


def text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > 250:
        return None
    if any(unicodedata.category(c) in {"Cc", "Cs"} for c in value):
        return None
    return value


def names(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 20:
        return ()
    result = tuple(name for item in value if (name := text(item)) is not None)
    return result if len(result) == len(value) else ()


def number(value: object, maximum: int = 9999) -> int | None:
    return value if type(value) is int and 1 <= value <= maximum else None


def release(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(-[0-9]{2})?(-[0-9]{2})?", value):
        return None
    try:
        date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
    except ValueError:
        return None
    return value


def isrc(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", value)
        else None
    )


def spotify_metadata(data: dict[str, Any]) -> CatalogMetadata:
    album = data.get("album")
    album = album if isinstance(album, dict) else {}
    artists = data.get("artists")
    album_artists = album.get("artists")
    released = release(album.get("release_date"))
    precision = album.get("release_date_precision")
    if released is not None and precision != {4: "year", 7: "month", 10: "day"}[len(released)]:
        released = None
    return CatalogMetadata(
        artists=names([a.get("name") for a in artists if isinstance(a, dict)])
        if isinstance(artists, list)
        else (),
        album=text(album.get("name")),
        album_artists=names([a.get("name") for a in album_artists if isinstance(a, dict)])
        if isinstance(album_artists, list)
        else (),
        release_date=released,
        track_number=number(data.get("track_number")),
        disc_number=number(data.get("disc_number"), 999),
        explicit=data.get("explicit") if type(data.get("explicit")) is bool else None,
    )


def apple_metadata(data: dict[str, Any]) -> CatalogMetadata:
    released = data.get("releaseDate")
    explicitness = data.get("trackExplicitness")
    album_artist = text(data.get("collectionArtistName"))
    return CatalogMetadata(
        artists=names([data.get("artistName")]),
        album=text(data.get("collectionName")),
        album_artists=(album_artist,) if album_artist else (),
        release_date=release(released[:10]) if isinstance(released, str) else None,
        track_number=number(data.get("trackNumber")),
        track_count=number(data.get("trackCount")),
        disc_number=number(data.get("discNumber"), 999),
        disc_count=number(data.get("discCount"), 999),
        explicit={"explicit": True, "cleaned": False, "notExplicit": False}.get(explicitness)
        if isinstance(explicitness, str)
        else None,
    )


def youtube_metadata(data: dict[str, Any]) -> CatalogMetadata:
    artists = data.get("artists")
    album = data.get("album")
    return CatalogMetadata(
        artists=names([a.get("name") for a in artists if isinstance(a, dict)])
        if isinstance(artists, list)
        else (),
        album=text(album.get("name")) if isinstance(album, dict) else None,
        explicit=data.get("isExplicit") if type(data.get("isExplicit")) is bool else None,
    )


def extracted_metadata(data: dict[str, Any]) -> CatalogMetadata:
    artist = text(data.get("artist"))
    album_artist = text(data.get("album_artist"))
    released = data.get("release_date")
    if isinstance(released, str) and re.fullmatch(r"[0-9]{8}", released):
        released = f"{released[:4]}-{released[4:6]}-{released[6:]}"
    return CatalogMetadata(
        artists=names(data.get("artists")) or ((artist,) if artist else ()),
        album=text(data.get("album")),
        album_artists=names(data.get("album_artists")) or ((album_artist,) if album_artist else ()),
        release_date=release(released),
        track_number=number(data.get("track_number")),
        disc_number=number(data.get("disc_number"), 999),
    )
